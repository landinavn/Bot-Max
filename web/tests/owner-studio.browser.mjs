import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";

// This suite targets the isolated owner TLS fixture and its local SMTP inbox.
const { OWNER_TLS_PORT: port, OWNER_MAIL_CODES: inbox, OWNER_SCREENSHOTS: screenshots } = process.env;
assert.match(port ?? "", /^\d{4,5}$/);
assert.ok(inbox);
const origin = "https://app.wish-bot.ru";
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM || "/usr/bin/chromium",
  args: ["--no-proxy-server", "--no-sandbox", "--disable-dev-shm-usage",
    "--host-resolver-rules=MAP app.wish-bot.ru 127.0.0.1:" + port],
});

async function shot(page, group, name, fullPage = true) {
  if (!screenshots) return;
  await page.evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].filter(element => {
      const area = element.getBoundingClientRect();
      return area.width && area.height;
    }).map(image => {
      image.loading = "eager";
      return image.decode();
    }));
  });
  const dir = join(screenshots, group);
  await mkdir(dir, { recursive: true });
  await page.screenshot({ path: join(dir, name + ".jpg"), fullPage, type: "jpeg", quality: 87 });
}

async function displayed(page, title) {
  await page.getByRole("heading", { name: title, exact: true }).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, title);
}

async function status(page, path) {
  return page.evaluate(async url => (await fetch(url)).status, path);
}

async function codeFor(index) {
  for (let attempt = 0; attempt < 30; attempt++) {
    const rows = await readFile(inbox, "utf8").catch(() => "");
    const code = rows.trim().split("\n")[index];
    if (/^\d{6}$/.test(code ?? "")) return code;
    await new Promise(resolve => setTimeout(resolve, 40));
  }
  throw Error("No code arrived in the fixture mailbox.");
}

const paths = [
  ["Заказы", "/account/orders", "orders", "Заказов в Web пока нет"],
  ["Мои работы", "/account/works", "works", "Здесь будут ваши работы"],
  ["Баланс", "/account/balance", "balance", "Нет доступных прав в Web"],
  ["Настройки", "/account?section=settings", "settings", "Документы и согласия"],
];

try {
  for (const [index, width] of [1440, 390].entries()) {
    const group = index === 0 ? "desktop" : "mobile";
    const context = await browser.newContext({
      viewport: { width, height: index === 0 ? 1040 : 844 },
      ignoreHTTPSErrors: true,
      httpCredentials: { username: "owner", password: "isolated-test-owner-password" },
    });
    let failOrders = true;
    const restricted = [];
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (/^\/api\/v1\/(?:commerce|account\/max-link|account\/image-balance|admin\/articles)/.test(url.pathname)) {
        restricted.push(url.pathname);
      }
      if (url.pathname === "/api/v1/account/orders" && failOrders) {
        failOrders = false;
        return route.fulfill({ status: 503, json: { error: { code: "service_unavailable" } } });
      }
      return route.continue();
    });
    const page = await context.newPage();
    await page.goto(origin + "/account");
    await displayed(page, "Вход в кабинет");
    await shot(page, group, "01-login");
    await page.getByRole("button", { name: "Обработка данных при входе" }).click();
    await page.getByRole("dialog", { name: "Обработка данных" }).waitFor();
    await page.getByText("Редакция owner-verification-1").waitFor();
    await page.keyboard.press("Escape");
    await page.getByLabel("Электронная почта").fill(index === 0 ? "owner@example.test" : "guest@example.test");
    // Prevent the fixture address or private one-time code from appearing in screenshots.
    await page.getByRole("button", { name: "Получить код" }).click();
    await displayed(page, "Введите код");
    const code = await codeFor(index);
    if (!index) {
      await page.getByLabel("Код из письма").fill(code === "000000" ? "000001" : "000000");
      await page.getByRole("button", { name: "Войти", exact: false }).click();
      await page.getByRole("alert").getByText("Код неверный или больше не действует.").waitFor();
    }
    await page.getByLabel("Код из письма").fill(code);
    await page.getByRole("button", { name: "Войти", exact: false }).click();
    await page.getByRole("heading", { name: /Подарок с вашей/ }).waitFor();
    await page.getByText("Пока нет работ", { exact: true }).waitFor();
    await page.getByText("Пока нет прав", { exact: true }).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await shot(page, group, "02-overview");

    await page.getByRole("link", { name: "Выбрать услугу" }).click();
    await displayed(page, "Услуги");
    assert.equal(await page.locator(".studio-service").count(), 10);
    await shot(page, group, "03-catalog");
    for (const button of await page.locator(".studio-service-button").all()) {
      await button.click();
      const modal = page.getByRole("dialog");
      await modal.waitFor();
      const href = await modal.getByRole("link", { name: "Открыть страницу услуги" }).getAttribute("href");
      assert.match(href, /^\/[-a-z]+\/$/);
      assert.equal(await status(page, href), 200, href);
      assert.equal(await modal.locator("input[type=file]").count(), 0);
      if ((await modal.getByRole("heading").innerText()) === "Персональные открытки") await shot(page, group, "04-service", false);
      await page.keyboard.press("Escape");
      await modal.waitFor({ state: "hidden" });
    }
    const nav = page.getByRole("navigation", { name: index === 0 ? "Разделы кабинета" : "Быстрая навигация" });
    for (const [title, path, file, text] of paths) {
      if (index && title === "Баланс") {
        await page.getByRole("button", { name: "Открыть меню" }).click();
        await page.getByRole("navigation", { name: "Разделы кабинета" }).getByRole("link", { name: title }).click();
      } else {
        await nav.getByRole("link", { name: index && title === "Мои работы" ? "Работы" : title, exact: true }).click();
      }
      if (title === "Заказы") {
        await page.getByRole("alert").waitFor();
        await shot(page, group, "11-retry");
        await page.getByRole("button", { name: "Повторить загрузку" }).click();
      }
      await page.waitForURL(origin + path);
      await displayed(page, title);
      await page.getByText(text, { exact: true }).waitFor();
      if (title === "Мои работы") {
        await page.getByLabel("Тип работы").selectOption("songs");
        await displayed(page, "Работ этого типа пока нет");
        await page.getByLabel("Тип работы").selectOption("");
        await displayed(page, "Здесь будут ваши работы");
      }
      if (title === "Настройки") await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).waitFor();
      await shot(page, group, { orders: "05-orders", works: "06-works", balance: "07-balance", settings: "08-settings" }[file]);
    }
    if (index === 0) {
      await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).click();
      await page.getByRole("button", { name: "Предоставить согласие", exact: true }).click();
      await page.getByRole("button", { name: "Подтвердить · Предоставить согласие" }).click();
      await page.getByText("Текущий статус — «Предоставлено».").waitFor();
      await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).click();
      await page.getByRole("button", { name: "Отозвать согласие", exact: true }).click();
      await page.getByRole("button", { name: "Подтвердить · Отозвать согласие" }).click();
      await page.getByText("Текущий статус — «Отозвано».").waitFor();
      await nav.getByRole("link", { name: "Администрирование" }).click();
      await displayed(page, "Администрирование");
      await page.getByRole("heading", { name: "Учётные записи Web" }).waitFor();
      await shot(page, group, "09-admin");
      await page.setViewportSize({ width: 390, height: 844 });
      await displayed(page, "Администрирование");
      await shot(page, "mobile", "09-admin");
      await page.setViewportSize({ width, height: 1040 });
    } else {
      await page.getByRole("button", { name: "Открыть меню" }).click();
      await shot(page, group, "10-menu", false);
      assert.equal(await page.getByRole("link", { name: "Администрирование" }).count(), 0);
      await page.keyboard.press("Escape");
      assert.equal(await page.getByRole("button", { name: "Открыть меню" }).getAttribute("aria-expanded"), "false");
      await page.goto(origin + "/account/admin");
      await page.getByText("Раздел доступен администраторам кабинета.").waitFor();
      assert.equal(await status(page, "/api/v1/admin/owner-cabinet"), 404);
    }
    await page.goto(origin + "/account/linking");
    await page.getByRole("heading", { name: "Связь с MAX" }).waitFor();
    for (const extraWidth of [320, 768]) {
      await page.setViewportSize({ width: extraWidth, height: 900 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    }
    await page.setViewportSize({ width, height: 900 });
    await page.getByRole("button", { name: "Выйти на всех устройствах" }).click();
    await shot(page, group, "12-confirm-logout", false);
    await page.getByRole("button", { name: "Отмена", exact: true }).click();
    await page.getByRole("heading", { name: "Связь с MAX" }).waitFor();
    await page.getByRole("button", { name: "Выйти на всех устройствах" }).click();
    if (index === 0) await page.getByRole("button", { name: "Завершить все сессии" }).click();
    else {
      await page.getByRole("button", { name: "Отмена", exact: true }).click();
      await page.getByRole("main").getByRole("button", { name: "Выйти", exact: true }).click();
    }
    await displayed(page, "Вход в кабинет");
    assert.deepEqual(restricted, []);
    assert.equal(await status(page, "/api/v1/me"), 401);
    await context.close();
    console.log(`PASS: ${group} ${width}px, real owner auth, ten cards, private API, states and navigation`);
  }
} finally {
  await browser.close();
}
