import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { chromium } from "playwright";

const origin = process.env.WEB_TEST_URL ?? "http://127.0.0.1:4173";
const report = JSON.parse(await readFile(".ssr/seo-report.json", "utf8"));
const paths = report.routes.filter(entry => entry.indexed).map(entry => entry.route);
assert.ok(paths.length >= 17, "Build production mode with synthetic release configuration before running this check");
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  args: ["--no-sandbox", "--disable-dev-shm-usage"],
});

async function isolated(options) {
  const context = await browser.newContext(options);
  await context.route("**/*", route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  return context;
}

const timings = [];
try {
  const noJs = await isolated({ javaScriptEnabled: false, viewport: { width: 390, height: 844 } });
  const doc = await noJs.newPage();
  for (const path of paths) {
    const response = await doc.goto(origin + path);
    assert.equal(response.status(), 200, path);
    assert.equal(await doc.locator("main h1").count(), 1, path);
    assert.ok((await doc.locator("main").textContent()).trim().length > 180, path);
    const canonical = path === "/" ? "/" : path + "/";
    assert.equal(await doc.locator('link[rel="canonical"]').getAttribute("href"), "https://app.wish-bot.ru" + canonical);
    assert.match(await doc.locator('meta[name="robots"]').getAttribute("content"), /^index,follow/);
    assert.equal(await doc.locator("main video[src], main audio[src]").count(), 0, path);
    if (path === "/ded-moroz") assert.match(await doc.locator("#family").textContent(), /двух–шести/);
  }
  await noJs.close();

  for (const [width, height] of [[390, 844], [1440, 900]]) {
    const context = await isolated({ viewport: { width, height }, reducedMotion: "reduce" });
    await context.addInitScript(() => {
      window.seoMetrics = { lcp: null, cls: 0 };
      new PerformanceObserver(entries => {
        for (const entry of entries.getEntries()) window.seoMetrics.lcp = entry.startTime;
      }).observe({ type: "largest-contentful-paint", buffered: true });
      new PerformanceObserver(entries => {
        for (const entry of entries.getEntries()) if (!entry.hadRecentInput) window.seoMetrics.cls += entry.value;
      }).observe({ type: "layout-shift", buffered: true });
    });
    const page = await context.newPage();
    for (const path of paths) {
      await page.goto(origin + path);
      await page.waitForLoadState("networkidle");
      const data = await page.evaluate(() => ({
        ...window.seoMetrics,
        scroll: document.documentElement.scrollWidth,
        firstViewBytes: performance.getEntriesByType("resource").reduce((total, entry) => total + entry.transferSize, 0),
        mediaRequests: performance.getEntriesByType("resource").filter(entry => /\.(mp4|mp3)$/.test(entry.name)).length,
      }));
      assert.ok(data.scroll <= width, path + " overflow at " + width);
      assert.equal(data.mediaRequests, 0, path);
      assert.ok(data.firstViewBytes < 2_300_000, path + " initial payload");
      assert.ok(data.cls <= 0.1, path + " layout shift");
      timings.push({ path, width, ...data });
    }
    await context.close();
  }
} finally {
  await browser.close();
}
await writeFile(".ssr/seo-browser-report.json", JSON.stringify({ noJsRoutes: paths.length, labSamples: timings }, null, 2) + "\n");
console.log("Passed no-JS indexing checks, responsive layout and media budgets on " + paths.length + " public routes.");
