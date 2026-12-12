import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";

const build = new URL("../dist-account-closed/", import.meta.url);
const account = { id: "dd39ef21-53df-4fb3-bc70-59cceae8400b", created_at: "2026-12-04T00:00:00Z" };
const calls = [];
const server = createServer(async (request, response) => {
  try {
    const url = new URL(request.url, "http://127.0.0.1");
    if (url.pathname === "/account" || /^\/account\/assets\/index-[a-zA-Z0-9_-]+\.(js|css)$/.test(url.pathname)) {
      const file = url.pathname === "/account" ? "closed-account/index.html" : url.pathname.slice("/account/".length);
      response.setHeader("Content-Type", file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : "text/html");
      response.end(await readFile(new URL(file, build)));
      return;
    }
    calls.push(url.pathname);
    response.setHeader("Content-Type", "application/json");
    const hasSession = request.headers.cookie?.includes("closed-test=1");
    const values = {
      "/api/v1/auth/csrf": { csrf_token: "7".repeat(64) },
      "/api/v1/auth/email/request": { challenge_id: "fixture-challenge", expires_in: 300 },
      "/api/v1/auth/email/verify": { account, csrf_token: "7".repeat(64) },
      "/api/v1/account/privacy/status": { permissions: [] },
      "/api/v1/account/privacy/documents": { documents: [] },
      "/api/v1/account/privacy/history": { events: [], next_before: null },
      "/api/v1/account/identities": { identities: [] },
      "/api/v1/account/max-link/status": { operation: null },
    };
    if (url.pathname === "/api/v1/me") {
      response.statusCode = hasSession ? 200 : 401;
      response.end(JSON.stringify(hasSession ? account : { error: { code: "unauthenticated" } }));
    } else if (url.pathname === "/api/v1/admin/site-stats" && hasSession) {
      const total = { opens: 4, max_clicks: 2, click_rate: 0.5 };
      response.end(JSON.stringify({
        start: "2026-12-01", end: "2026-12-07", period: url.searchParams.get("period") ?? "day",
        total, periods: [{ key: "2026-12-01", ...total }],
        services: [{ key: "ded-moroz", ...total }], sources: [{ key: "yandex_paid", ...total }],
        campaigns: [{ key: "ded_moroz_2026", ...total }], destinations: [],
      }));
    } else if (values[url.pathname]) {
      if (url.pathname === "/api/v1/auth/email/verify") response.setHeader("Set-Cookie", "closed-test=1; Path=/; HttpOnly");
      response.end(JSON.stringify(values[url.pathname]));
    } else {
      response.statusCode = 404;
      response.end("{}");
    }
  } catch {
    response.statusCode = 500;
    response.end();
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const url = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true,
  args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
try {
  for (const width of [390, 1440]) {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    try {
      await page.route("**/*", route => route.request().url().startsWith(url + "/") ? route.continue() : route.abort());
      await page.goto(url + "/account");
      await page.getByLabel("Электронная почта").fill("owner@example.test");
      await page.getByRole("button", { name: "Получить код" }).click();
      await page.getByLabel("Код из письма").fill("123456");
      await page.getByRole("button", { name: "Войти", exact: true }).click();
      await page.getByRole("heading", { name: "Привязать MAX" }).waitFor();
      const dashboard = page.getByRole("region", { name: "Статистика сайта", exact: true });
      await dashboard.getByText("50 %", { exact: true }).first().waitFor();
      await dashboard.getByRole("combobox", { name: "Группировка" }).selectOption("month");
      const report = page.waitForRequest(request => new URL(request.url()).searchParams.get("period") === "month");
      await dashboard.getByRole("button", { name: "Обновить" }).click();
      await report;
      assert.equal(await page.getByText("Тестовый кабинет").count(), 0);
      assert.equal(await page.locator('meta[name="robots"]').getAttribute("content"), "noindex,nofollow");
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    } finally { await page.close(); }
  }
  assert.ok(calls.every(path => path.startsWith("/api/v1/") && !path.includes("commerce")));
  console.log("Closed account browser checks passed at 390 px and 1440 px.");
} finally {
  await browser.close();
  await new Promise(resolve => server.close(resolve));
}
