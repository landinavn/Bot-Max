import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";

// This suite targets local TLS/SMTP and the isolated MAX adapter socket, never production.
const { OWNER_TLS_PORT: port, OWNER_MAIL_CODES: inbox, OWNER_SCREENSHOTS: screenshots,
  OWNER_MAX_DRIVER: driver, OWNER_FIXTURE_PYTHON: python } = process.env;
assert.match(port ?? "", /^\d{4,5}$/);
assert.ok(inbox && driver && python);
const origin = "https://app.wish-bot.ru";
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM || "/usr/bin/chromium",
  args: ["--no-proxy-server", "--no-sandbox", "--disable-dev-shm-usage",
    "--host-resolver-rules=MAP app.wish-bot.ru 127.0.0.1:" + port],
});

async function shot(page, group, name) {
  if (!screenshots) return;
  await page.evaluate(async () => { await document.fonts.ready; });
  const dir = join(screenshots, group);
  await mkdir(dir, { recursive: true });
  await page.screenshot({ path: join(dir, name + ".jpg"), fullPage: false, type: "jpeg", quality: 87,
    animations: "disabled", mask: [page.locator("output")], maskColor: "#e9dce0" });
}

async function codeFor(index) {
  for (let attempt = 0; attempt < 75; attempt++) {
    const rows = await readFile(inbox, "utf8").catch(() => "");
    const code = rows.trim().split("\n")[index];
    if (/^\d{6}$/.test(code ?? "")) return code;
    await new Promise(resolve => setTimeout(resolve, 40));
  }
  throw Error("No code arrived in the fixture mailbox.");
}

const settingsPath = "/account?section=settings";
const balancePath = "/account/balance";
const linkPath = "/api/v1/account/max-link/";
function actInMax(actor, code) {
  const result = execFileSync(python, ["-B", driver, String(actor)], { input: code, encoding: "utf8" });
  return result.trim();
}

try {
  for (const [index, width] of [1440, 390].entries()) {
    const group = index ? "mobile" : "desktop";
    const context = await browser.newContext({
      viewport: { width, height: 900 }, ignoreHTTPSErrors: true,
      httpCredentials: { username: "owner", password: "isolated-test-owner-password" },
    });
    let balanceDown = false;
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (balanceDown && url.pathname === "/api/v1/account/image-balance") {
        return route.fulfill({ status: 503, json: { error: { code: "image_balance_unavailable" } } });
      }
      return route.continue();
    });
    try {
      const page = await context.newPage();
      await page.goto(origin + settingsPath);
      await page.getByLabel("Электронная почта").fill(index ? "guest@example.test" : "owner@example.test");
      await page.getByRole("button", { name: "Получить код" }).click();
      await page.getByLabel("Код из письма").fill(await codeFor(index));
      await page.getByRole("button", { name: "Войти", exact: true }).click();
      const requestCode = page.getByRole("button", { name: "Получить код привязки" });
      await page.getByText("Запросите одноразовый код", { exact: false }).waitFor();
      await shot(page, group, "01-before-link");
      const mutationStatus = (method, body) => page.evaluate(async ({ method, body, linkPath }) =>
        (await fetch(linkPath + method, { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body) })).status, { method, body, linkPath });
      assert.equal(await mutationStatus("start", {}), 403);
      await requestCode.click();
      const output = page.locator("output");
      await output.waitFor();
      await shot(page, group, "02-one-time-code");
      if (index) {
        assert.equal(actInMax(42, await output.innerText()), "conflict");
        await page.getByRole("button", { name: "Проверить состояние" }).click();
        await page.getByText(/Один из профилей уже связан/).waitFor();
        await shot(page, group, "03-conflict");
        await requestCode.click();
        await output.waitFor();
      }
      const code = await output.innerText();
      assert.equal(actInMax(index ? 57 : 42, code), "max_confirmed");
      await page.getByRole("button", { name: "Проверить состояние" }).click();
      const confirm = page.getByRole("button", { name: "Подтвердить в Web" });
      await confirm.waitFor();
      await shot(page, group, "04-confirmed-by-max");
      await confirm.click();
      await page.getByRole("heading", { name: "Профиль MAX связан" }).waitFor();
      await shot(page, group, "05-linked");
      assert.equal(actInMax(index ? 57 : 42, code), "refused");
      await page.goto(origin + balancePath);
      const balance = page.locator(".studio-balance-summary");
      await balance.getByText("Общий остаток для открыток и карт желаний").waitFor();
      assert.equal(await balance.locator("strong").innerText(), index ? "3" : "7");
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await shot(page, group, "06-balance");
      balanceDown = true;
      await page.reload();
      await page.getByRole("alert").getByText("Не удалось загрузить баланс генераций.", { exact: false }).waitFor();
      assert.equal(await balance.count(), 0);
      await shot(page, group, "07-balance-unavailable");
      balanceDown = false;
      await page.getByRole("button", { name: "Повторить загрузку" }).click();
      await balance.getByText("Общий остаток для открыток и карт желаний").waitFor();
      for (const url of ["/api/v1/commerce/packages", "/api/v1/commerce/checkout", "/api/v1/generate"]) {
        const status = await page.evaluate(async url => (await fetch(url)).status, url);
        assert.equal(status, 404);
      }
    } finally { await context.close(); }
    console.log(`PASS: ${group} email, CSRF, local MAX IPC, one-use link, balance and unavailable state`);
  }
} finally { await browser.close(); }
