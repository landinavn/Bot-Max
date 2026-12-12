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
  await paint(page);
  const dir = join(screenshots, group);
  await mkdir(dir, { recursive: true });
  await page.screenshot({ path: join(dir, name + ".jpg"), fullPage, animations: "disabled", type: "jpeg", quality: 87 });
}

async function paint(page) {
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

async function dialogInView(page, dialog) {
  await dialog.waitFor();
  await paint(page);
  const visible = await dialog.evaluate(element => {
    const heading = element.querySelector("h2");
    const rect = element.getBoundingClientRect();
    const title = heading.getBoundingClientRect();
    const { offsetLeft, offsetTop, width, height } = visualViewport;
    return element.matches(":modal")
      && rect.width > 0 && rect.height > 0
      && rect.left >= offsetLeft && rect.right <= offsetLeft + width
      && rect.top >= offsetTop && rect.bottom <= offsetTop + height
      && heading.contains(document.elementFromPoint(title.left + title.width / 2, title.top + title.height / 2));
  });
  assert.equal(visible, true, "Dialog and visible heading must be inside the viewport above the backdrop");
}

async function assertButtonContrast(button, state) {
  await button.evaluate(async element => {
    await Promise.all(element.getAnimations().map(animation => animation.finished.catch(() => {})));
  });
  const ratio = await button.evaluate(element => {
    const style = getComputedStyle(element);
    const luminance = color => color.match(/[\d.]+/g).slice(0, 3).map(Number)
      .map(value => value / 255)
      .map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
      .reduce((sum, value, index) => sum + value * [0.2126, 0.7152, 0.0722][index], 0);
    const [light, dark] = [luminance(style.color), luminance(style.backgroundColor)].sort((a, b) => b - a);
    return (light + 0.05) / (dark + 0.05);
  });
  assert.ok(ratio >= 4.5, state + " contrast " + ratio.toFixed(2));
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
const specificPermissions = [
  ["Обработка фотографий", "Для заказов с фотографиями"],
  ["Разрешение на фото другого человека", "Для фото другого человека"],
  ["Данные ребёнка", "Подтверждение законного представителя"],
  ["Публикация в портфолио", "Разрешение на публикацию конкретной работы"],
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
    const emailReady = Promise.withResolvers();
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === "/api/v1/auth/email/request") return emailReady.promise.then(() => route.continue());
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
    const signIn = page.getByRole("button", { name: "Получить код" });
    await assertButtonContrast(signIn, "Primary");
    await signIn.hover();
    await assertButtonContrast(signIn, "Primary hovered");
    await page.mouse.move(1, 1);
    await shot(page, group, "01-login");
    await page.getByRole("button", { name: "Обработка данных при входе" }).click();
    await dialogInView(page, page.getByRole("dialog", { name: "Обработка данных" }));
    await page.getByText("Редакция owner-verification-1").waitFor();
    await page.keyboard.press("Escape");
    await page.getByLabel("Электронная почта").fill(index === 0 ? "owner@example.test" : "guest@example.test");
    // Prevent the fixture address or private one-time code from appearing in screenshots.
    await signIn.click();
    const pending = page.getByRole("button", { name: "Подождите…" });
    assert.ok(await pending.isDisabled());
    await assertButtonContrast(pending, "Primary disabled");
    emailReady.resolve();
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
      await dialogInView(page, modal);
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
        const retry = page.getByRole("button", { name: "Повторить загрузку" });
        await assertButtonContrast(retry, "Retry");
        await retry.hover();
        await assertButtonContrast(retry, "Retry hovered");
        await page.mouse.move(1, 1);
        await retry.focus();
        await page.keyboard.press("Shift+Tab");
        await page.keyboard.press("Tab");
        assert.ok(await retry.evaluate(element => element.matches(":focus-visible")));
        await assertButtonContrast(retry, "Retry focused");
        await shot(page, group, "11-retry");
        await page.keyboard.press("Enter");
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
      if (title === "Настройки") {
        for (const [permission, label] of specificPermissions) {
          const card = page.getByRole("article").filter({ has: page.getByRole("heading", { name: permission, exact: true }) });
          await card.getByText(label, { exact: true }).waitFor();
        }
        await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).waitFor();
      }
      await shot(page, group, { orders: "05-orders", works: "06-works", balance: "07-balance", settings: "08-settings" }[file]);
    }
    if (index === 0) {
      await page.getByRole("button", { name: "Документ · Обработка фотографий" }).click();
      await page.getByText("Точная версия owner-verification-1 · ru").waitFor();
      assert.equal(await page.getByRole("button", { name: "Предоставить согласие", exact: true }).count(), 0);
      await page.getByRole("button", { name: "Закрыть документ" }).click();
      await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).click();
      await page.getByRole("button", { name: "Предоставить согласие", exact: true }).click();
      await page.getByRole("button", { name: "Подтвердить · Предоставить согласие" }).click();
      await page.getByText("Текущий статус — «Предоставлено».").waitFor();
      await page.getByRole("button", { name: "Документ · Рекламные уведомления" }).click();
      await page.getByRole("button", { name: "Отозвать согласие", exact: true }).click();
      await page.getByRole("button", { name: "Подтвердить · Отозвать согласие" }).click();
      await page.getByText("Текущий статус — «Отозвано».").waitFor();
      const history = page.getByRole("region", { name: "История разрешений" });
      await history.getByText(/Отозвать согласие ·/).waitFor();
      for (const [size, height, folder] of [[1440, 1040, "desktop"], [390, 844, "mobile"]]) {
        await page.setViewportSize({ width: size, height });
        const separation = await history.locator(".account-permission-event").first().evaluate(entry =>
          entry.querySelector("small").getBoundingClientRect().top - entry.querySelector("strong").getBoundingClientRect().bottom);
        assert.ok(separation >= 4, "Consent history title and action must not run together");
        await history.scrollIntoViewIfNeeded();
        await shot(page, folder, "13-permission-history", false);
      }
      await page.setViewportSize({ width, height: 1040 });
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
    const logoutAll = page.getByRole("button", { name: "Выйти на всех устройствах" });
    const confirmation = page.getByRole("dialog", { name: "Выйти на всех устройствах?" });
    await logoutAll.scrollIntoViewIfNeeded();
    assert.ok(await page.evaluate(() => scrollY > 200), "Confirmation must be tested with the settings page scrolled");
    await logoutAll.click();
    await dialogInView(page, confirmation);
    await assertButtonContrast(confirmation.getByRole("button", { name: "Завершить все сессии" }), "Logout primary");
    await assertButtonContrast(confirmation.getByRole("button", { name: "Отмена", exact: true }), "Logout secondary");
    await shot(page, group, "12-confirm-logout", false);
    if (index === 1) {
      await page.setViewportSize({ width: 320, height: 560 });
      await dialogInView(page, confirmation);
      await page.setViewportSize({ width, height: 900 });
    }
    await confirmation.getByRole("button", { name: "Отмена", exact: true }).click();
    await confirmation.waitFor({ state: "hidden" });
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
    console.log(`PASS: ${group} ${width}px, visible dialogs after scroll, button contrast, consent settings, auth and ten cards`);
  }
} finally {
  await browser.close();
}
