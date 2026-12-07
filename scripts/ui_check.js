// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 Greg Pfountz. Free software under the GNU GPL version 3; see LICENSE.
// Look at the web page at phone, iPad and desktop sizes, light and dark, and fail on
// horizontal overflow, console errors or empty tiles. Needs Playwright for Node.
//   python scripts/ui_serve.py &   then   node scripts/ui_check.js [outdir]
const { chromium } = require("playwright");
const out = process.argv[2] || "/tmp/ws-ui-shots";
const sizes = { phone: [390, 844], ipad: [820, 1180], desktop: [1440, 900] };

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
        await page.click(`#tab-${view}`);
        const ready = { now: "#g-temp .g-bar", history: "#charts svg path", records: "#records tr" }[view];
        await page.waitForSelector(ready, { timeout: 10000 }).catch(() => fail(`${name} ${scheme}: ${view} never showed ${ready}`));
        await page.waitForTimeout(300);
        if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)) fail(`${name} ${scheme} ${view}: horizontal overflow`);
        await page.screenshot({ path: `${out}/${name}-${scheme}-${view}.png`, fullPage: true });
      }
      if (errors.length) fail(`${name} ${scheme}: ${errors.join("; ")}`);
      await ctx.close();
    }
  }
  await browser.close();
  console.log(failures ? `${failures} problem(s)` : `ok, screenshots in ${out}`);
  process.exit(failures ? 1 : 0);
})();
