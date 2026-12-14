// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 Greg Pfountz. Free software under the GNU GPL version 3; see LICENSE.
// Look at the web page at narrow (320 px), phone, iPad and desktop sizes, light and dark, and fail on
// horizontal overflow, a wrapped or overlapped header, rain figures on more than one line, console errors or empty tiles.
// Also checks that a sideways swipe on a phone changes view, except on a History chart. Needs Playwright for Node.
//   python scripts/ui_serve.py &   then   node scripts/ui_check.js [outdir]
const { chromium } = require("playwright");
const out = process.argv[2] || "/tmp/ws-ui-shots";
const sizes = { narrow: [320, 640], phone: [390, 844], ipad: [820, 1180], desktop: [1440, 900] };

(async () => {
  require("fs").mkdirSync(out, { recursive: true });
  const browser = await chromium.launch();
  let failures = 0;
  const fail = (msg) => { failures += 1; console.error("FAIL", msg); };
  for (const [name, [width, height]] of Object.entries(sizes)) {
    for (const scheme of ["light", "dark"]) {
      const ctx = await browser.newContext({ viewport: { width, height }, colorScheme: scheme });
      const page = await ctx.newPage();
      const errors = [];
      page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
      page.on("pageerror", (e) => errors.push(String(e)));
      await page.goto("http://127.0.0.1:8099/");
      await page.waitForFunction(() => document.getElementById("t-temp").textContent !== "--");
      for (const view of ["now", "history", "records"]) {
        // Narrow screens fold the view switch into a menu button.
        if (await page.isVisible("#menu-btn")) await page.click("#menu-btn");
        await page.click(`#tab-${view}`);
        const head = await page.evaluate(() => {
          const t = document.getElementById("title"), u = document.getElementById("updated");
          const tabs = document.querySelector(".tabs"), name = t.classList.contains("sr") ? document.getElementById("station") : t;
          const nb = name.getBoundingClientRect(), ub = u.getBoundingClientRect();
          return { wrapped: Math.abs(nb.top + nb.height / 2 - (ub.top + ub.height / 2)) > 6 || u.getClientRects().length > 1,
            overlap: getComputedStyle(tabs).display !== "none" && tabs.getBoundingClientRect().left < ub.right && tabs.getBoundingClientRect().top < ub.bottom };
        });
        if (head.wrapped) fail(`${name} ${scheme} ${view}: station name and update time not on one line`);
        if (head.overlap) fail(`${name} ${scheme} ${view}: view switch overlaps the update time`);
        const ready = { now: "#g-temp .g-bar", history: "#charts svg path", records: "#records tr" }[view];
        await page.waitForSelector(ready, { timeout: 10000 }).catch(() => fail(`${name} ${scheme}: ${view} never showed ${ready}`));
        await page.waitForTimeout(300);
        if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)) fail(`${name} ${scheme} ${view}: horizontal overflow`);
        if (view === "now" && await page.evaluate(() => new Set([...document.querySelectorAll(".kv4 > div")]
          .map((d) => Math.round(d.getBoundingClientRect().top))).size > 1)) fail(`${name} ${scheme}: rain Rate, Week, Month, Year not on one line`);
        await page.screenshot({ path: `${out}/${name}-${scheme}-${view}.png`, fullPage: true });
        if (view === "records") {
          // The first column of Records and of the daily summary must stay put, and stay opaque, while the table scrolls sideways.
          await page.waitForSelector("#daily tbody tr", { timeout: 10000 }).catch(() => fail(`${name} ${scheme}: daily summary never loaded`));
          for (const [label, id] of [["records", "records"], ["daily summary", "daily"]]) {
            const col = await page.evaluate((id) => {
              const table = document.getElementById(id), box = table.closest(".scroll"), cells = [...table.querySelectorAll("tr > :first-child")];
              const before = cells.map((c) => c.getBoundingClientRect().left);
              box.scrollLeft = box.scrollWidth;
              const moved = cells.some((c, i) => Math.abs(c.getBoundingClientRect().left - before[i]) > 1);
              const clear = cells.some((c) => { const bg = getComputedStyle(c).backgroundColor; return bg === "transparent" || /rgba\(.*, 0\)$/.test(bg); });
              return { scrolls: box.scrollLeft > 0, moved, clear };
            }, id);
            if (col.moved) fail(`${name} ${scheme}: ${label} first column scrolled away`);
            if (col.clear) fail(`${name} ${scheme}: ${label} first column is see-through`);
            if (col.scrolls) await page.locator(`#${id}`).locator("xpath=ancestor::div[contains(@class,'panel')][1]").screenshot({ path: `${out}/${name}-${scheme}-${id}-scrolled.png` });
          }
        }
      }
      if (errors.length) fail(`${name} ${scheme}: ${errors.join("; ")}`);
      await ctx.close();
    }
  }
  // History day ticks fall on the station's local midnights, including across both daylight saving changes.
  {
    const page = await browser.newPage();
    await page.goto("http://127.0.0.1:8099/");
    await page.waitForFunction(() => document.getElementById("t-temp").textContent !== "--");
    const bad = await page.evaluate(() => {
      const spans = [[Date.UTC(2026, 2, 1) / 1000, Date.UTC(2026, 2, 15) / 1000], [Date.UTC(2026, 9, 25) / 1000, Date.UTC(2026, 10, 5) / 1000],
        [Date.UTC(2025, 0, 1) / 1000, Date.UTC(2026, 11, 1) / 1000]];
      return spans.flatMap(([a, b]) => timeTicks(a, b)).map((tk) => fmtDate(tk.t, { hour: "numeric", minute: "2-digit", hourCycle: "h23" }))
        .filter((hm) => hm !== "00:00");
    });
    if (bad.length) fail(`history day ticks not at local midnight: ${bad.slice(0, 5).join(", ")}`);
    await page.close();
  }
  // Swipes on an emulated iPhone: left on Now goes to History; left on a History chart (which moves the cursor) stays.
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const page = await ctx.newPage();
    await page.goto("http://127.0.0.1:8099/");
    await page.evaluate(() => localStorage.setItem("view", "now"));
    await page.reload();
    await page.waitForSelector("#g-temp .g-bar");
    const cdp = await ctx.newCDPSession(page);
    const swipe = async (x0, x1, y) => {
      await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: x0, y }] });
      for (let i = 1; i <= 6; i++) await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: x0 + (x1 - x0) * i / 6, y }] });
      await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
      await page.waitForTimeout(400);
      return page.evaluate(() => document.querySelector('.tabs [aria-selected="true"]').dataset.view);
    };
    if (await swipe(300, 100, 400) !== "history") fail("phone: swipe left on Now did not open History");
    await page.waitForSelector("#charts svg path", { timeout: 10000 }).catch(() => {});
    const y = await page.evaluate(() => { const r = document.querySelector("#row-humidity .plot").getBoundingClientRect(); return r.top + r.height / 2; });
    if (await swipe(330, 150, y) !== "history") fail("phone: swipe on a History chart changed view");
    await ctx.close();
  }
  await browser.close();
  console.log(failures ? `${failures} problem(s)` : `ok, screenshots in ${out}`);
  process.exit(failures ? 1 : 0);
})();
