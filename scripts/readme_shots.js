// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 Greg Pfountz. Free software under the GNU GPL version 3; see LICENSE.
// Take the README screenshots in docs/images from the TEST station: Now on desktop, iPad and iPhone in light and dark,
// plus History and Records on desktop. Needs Playwright for Node. Compress the PNGs afterwards (for example with pngquant).
//   python scripts/ui_serve.py &   then   node scripts/readme_shots.js [outdir]
const { chromium } = require("playwright");
const out = process.argv[2] || "docs/images";
const shots = [
  // [file name, view, width, device scale, History range]; each shot is the full page, so the height only sets the minimum.
  ["desktop", "now", 1440, 1],
  ["ipad", "now", 820, 1],
  ["iphone", "now", 390, 2],
  ["desktop-history", "history", 1440, 1, "30d"],
  ["desktop-records", "records", 1440, 1],
];

(async () => {
  require("fs").mkdirSync(out, { recursive: true });
  const browser = await chromium.launch();
  for (const [name, view, width, deviceScaleFactor, range] of shots) {
    for (const scheme of ["light", "dark"]) {
      const ctx = await browser.newContext({ viewport: { width, height: 300 }, deviceScaleFactor, colorScheme: scheme });
      const page = await ctx.newPage();
      await page.goto("http://127.0.0.1:8099/");
      await page.waitForFunction(() => document.getElementById("t-temp").textContent !== "--");
      if (await page.isVisible("#menu-btn")) await page.click("#menu-btn");
      await page.click(`#tab-${view}`);
      const ready = { now: "#g-temp .g-bar", history: "#charts svg path", records: "#daily tbody tr" }[view];
      await page.waitForSelector(ready, { timeout: 15000 });
      if (range) {
        await page.click(`#ranges [data-range="${range}"]`);
        await page.waitForTimeout(1500);
      }
      await page.waitForTimeout(800);
      await page.screenshot({ path: `${out}/${name}-${scheme}.png`, fullPage: true });
      await ctx.close();
    }
  }
  await browser.close();
  console.log(`screenshots in ${out}`);
})();
