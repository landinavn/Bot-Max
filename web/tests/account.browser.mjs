import { chromium } from "playwright";
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const base = "http://127.0.0.1:4173";
const out = process.env.WEB_ACCOUNT_SCREENSHOT_DIR ?? "test-results/account";
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: "reduce" });
const external = [], exceptions = [];
await context.route("**/*", route => {
  const url = new URL(route.request().url());
  if (url.origin === base) return route.continue();
  external.push(url.origin);
  return route.abort();
});
const page = await context.newPage();
page.on("pageerror", error => exceptions.push(error.message));
const getButton = name => page.getByRole("button", { name, exact: true });
const goto = path => page.goto(base + path, { waitUntil: "domcontentloaded" });
const text = message => page.getByText(message, { exact: false }).first().waitFor();
async function nav(label) {
  if (await getButton("Меню кабинета").isVisible()) await getButton("Меню кабинета").click();
  await page.getByRole("navigation", { name: "Личный кабинет" }).getByRole("link", { name: label, exact: true }).click();
}
async function signIn(email, { wrongCode = false } = {}, pageForLogin = page) {
  const page = pageForLogin;
  const getButton = name => page.getByRole("button", { name, exact: true });
  await page.getByLabel("Тестовый email").selectOption(email);
  await getButton("Получить код").click();
  await page.getByLabel("Шестизначный код").waitFor();
  await getButton("Открыть тестовый ящик").click();
  if (wrongCode) {
    const correct = await page.locator("#test-code-output").textContent();
    await page.getByLabel("Шестизначный код").fill(correct === "654321" ? "123456" : "654321");
    await getButton("Войти").click();
    await page.getByText("Код неверный или больше не действует.").waitFor();
  }
  await getButton("Вставить код").click();
  await getButton("Войти").click();
  await page.getByRole("heading", { name: "Личный кабинет", exact: true }).waitFor();
  await page.getByText("Ваши подарки и творческие работы").waitFor();
}
async function actionFor(name, action) {
  await getButton("Документ · " + name).click();
  await text("Точная версия TEST-1");
  await getButton(action).click();
  await getButton("Подтвердить · " + action).click();
}
async function deny(route, code, status) {
  await page.route(route, interception => interception.fulfill({
    status, contentType: "application/json", body: JSON.stringify({ error: { code } }),
  }), { times: 1 });
}

try {
  await mkdir(out, { recursive: true });
  await goto("/login");
  await page.getByLabel("Тестовый email").waitFor();
  assert.equal(await page.locator('meta[name="robots"]').getAttribute("content"), "noindex,nofollow");
  await page.route("**/api/v1/auth/email/request", route => route.fulfill({
    json: { challenge_id: "01010101-0101-4101-8101-010101010101", expires_in: 1 },
  }), { times: 1 });
  await getButton("Получить код").click();
  await text("Срок действия кода закончился.");
  await getButton("Отправить код ещё раз").waitFor();
  await getButton("Выбрать другой email").click();
  await deny("**/api/v1/auth/email/request", "rate_limited", 429);
  await getButton("Получить код").click();
  await text("Слишком много запросов.");
  await signIn("studio@example.test", { wrongCode: true });
  const cookies = await context.cookies();
  assert.ok(cookies.some(cookie => cookie.name === "wish_dev_session" && cookie.httpOnly && cookie.sameSite === "Lax"));
  await page.screenshot({ path: `${out}/account-desktop.png`, fullPage: true });

  await nav("Мои работы");
  await page.getByLabel("Тип работы").selectOption("songs");
  await getButton("Открыть работу «Мелодия для близких»").waitFor();
  assert.equal(await page.locator(".account-work").count(), 1);
  await getButton("Открыть работу «Мелодия для близких»").click();
  assert.equal(await page.locator("audio[src]").count(), 0);
  await getButton("Открыть аудиоплеер").click();
  assert.equal(await page.locator("audio[src]").count(), 1);
  await page.locator("audio").evaluate(audio => audio.play());
  assert.ok(await page.locator("audio").evaluate(audio => !audio.paused));
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("dialog[open]").count(), 0);
  assert.ok(await getButton("Открыть работу «Мелодия для близких»").evaluate(element => element === document.activeElement));
  await page.getByLabel("Тип работы").selectOption("musical-postcards");
  await getButton("Открыть работу «Зимние огни»").click();
  assert.equal(await page.locator("video[src]").count(), 0);
  await getButton("Открыть видеоплеер").click();
  await page.locator("video").evaluate(video => video.play());
  assert.ok(await page.locator("video").evaluate(video => video.videoWidth > 0));
  await page.keyboard.press("Escape");
  await page.getByLabel("Тип работы").selectOption("postcards");
  await getButton("Открыть работу «Тёплые слова»").click();
  await page.locator("dialog img").waitFor();
  await page.keyboard.press("Escape");

  await nav("Мои заказы");
  await page.locator(".account-order").first().waitFor();
  assert.equal(await page.locator(".account-order").count(), 10);
  for (const state of ["Ожидает оплаты", "Оплачен", "Ожидает генерации", "Выполняется", "Готов", "Доставлен", "Требует сверки", "Отменён"]) {
    assert.ok(await page.getByText(state, { exact: true }).count() > 0);
  }
  await page.locator(".account-order summary").getByText("Бумажная история").click();
  await text("требует ручной сверки");
  await nav("Баланс и права");
  await page.locator(".account-grant").first().waitFor();
  assert.equal(await page.locator(".account-grant").count(), 4);
  await text("Доступный остаток не подтверждён.");

  await nav("Привязка MAX");
  await getButton("Получить код привязки").click();
  await getButton("Подтвердить в TEST MAX").waitFor();
  assert.equal(await page.getByRole("link", { name: "Открыть бота MAX" }).getAttribute("href"), "https://max.ru/se14596751_1_bot");
  assert.equal(await getButton("Подтвердить в Web").count(), 0);
  await getButton("Отменить привязку").click();
  await text("Операция отменена");
  await getButton("Получить код привязки").click();
  await getButton("Подтвердить в TEST MAX").click();
  await getButton("Подтвердить в Web").click();
  await text("Профиль MAX связан");
  await nav("Баланс и права");
  await page.getByRole("region", { name: "Справка по правам MAX" }).getByText("Происхождение остатка неизвестно").waitFor();

  await nav("Конфиденциальность");
  const marketing = "Рекламные уведомления", analytics = "Аналитика браузера";
  const pref = name => page.locator(".account-pref").filter({ has: page.getByRole("heading", { name, exact: true }) });
  await pref(marketing).getByText("Не предоставлено").waitFor();
  await pref(analytics).getByText("Не предоставлено").waitFor();
  await getButton("Документ · Обработка фотографий").click();
  await text("Точная версия TEST-1");
  assert.equal(await getButton("Предоставить согласие").count(), 0);
  await getButton("Закрыть документ").click();

  await page.route("**/api/v1/account/privacy/challenge", route =>
    route.continue({ headers: { ...route.request().headers(), "x-csrf-token": "0".repeat(64) } }), { times: 1 });
  await getButton("Документ · " + marketing).click();
  await getButton("Предоставить согласие").click();
  await text("Подтверждение безопасности истекло.");
  let oldDecision;
  await page.route("**/api/v1/account/privacy/decision", route => {
    oldDecision = route.request().postData();
    return route.continue();
  }, { times: 1 });
  await getButton("Предоставить согласие").click();
  await getButton("Подтвердить · Предоставить согласие").click();
  await pref(marketing).getByText("Предоставлено", { exact: true }).waitFor();

  await deny("**/api/v1/account/privacy/withdraw", "withdrawal_unconfirmed", 503);
  await actionFor(marketing, "Отозвать согласие");
  await text("Отзыв пока не подтверждён.");
  await pref(marketing).getByText("Предоставлено", { exact: true }).waitFor();
  await getButton("Подтвердить · Отозвать согласие").click();
  await pref(marketing).getByText("Отозвано", { exact: true }).waitFor();

  await page.route("**/api/v1/account/privacy/decision", route => route.continue({ postData: oldDecision }), { times: 1 });
  await actionFor(marketing, "Предоставить согласие");
  await text("Получена ранее выданная квитанция.");
  await pref(marketing).getByText("Отозвано", { exact: true }).waitFor();

  await deny("**/api/v1/account/privacy/decision", "challenge_expired", 409);
  await actionFor(analytics, "Отказаться");
  await text("Время подтверждения истекло.");
  await deny("**/api/v1/account/privacy/challenge", "document_changed", 409);
  await getButton("Документ · " + analytics).click();
  await getButton("Отказаться").click();
  await text("Версия документа изменилась.");
  await deny("**/api/v1/account/privacy/documents/*", "access_denied", 404);
  await getButton("Документ · " + analytics).click();
  await text("Этот документ или действие недоступны.");
  await actionFor(analytics, "Отказаться");
  await pref(analytics).getByText("Отклонено", { exact: true }).waitFor();
  await actionFor(analytics, "Предоставить согласие");
  await pref(analytics).getByText("Предоставлено", { exact: true }).waitFor();
  await actionFor(analytics, "Отозвать согласие");
  await pref(analytics).getByText("Отозвано", { exact: true }).waitFor();
  await actionFor(marketing, "Отказаться");
  await pref(marketing).getByText("Отклонено", { exact: true }).waitFor();
  await getButton("Загрузить ещё").click();
  await getButton("Загрузить ещё").waitFor({ state: "hidden" });
  await deny("**/api/v1/account/privacy/status", "privacy_unavailable", 503);
  await nav("Обзор");
  await nav("Конфиденциальность");
  await text("Раздел конфиденциальности сейчас недоступен.");

  await nav("Мои данные");
  const writes = [];
  const record = request => { if (request.method() === "POST") writes.push(request.url()); };
  page.on("request", record);
  await page.getByLabel("Что вы хотите запросить?").selectOption("work");
  await page.getByLabel("Работа", { exact: true }).selectOption({ label: "Тёплые слова" });
  assert.equal(await getButton("Добавить тестовый запрос").isDisabled(), true);
  await page.getByLabel("Подтверждаю тестовое действие").check();
  await getButton("Добавить тестовый запрос").click();
  await text("Тестовый запрос TEST-DATA-01 добавлен.");
  await getButton("Посмотреть справку о запросах данных").click();
  await page.waitForFunction(() => [...document.querySelectorAll('[role="status"]')].length >= 2);
  assert.deepEqual(writes, [], "the request form cannot call a real mutation");
  page.off("request", record);

  await nav("Настройки");
  for (const legal of ["/legal/offer", "/legal/privacy", "/legal/consent", "/legal/photo-rules", "/legal/cookies", "/contacts"]) {
    await goto(legal);
    await text("Тестовый документ");
    assert.equal(await page.locator('meta[name="robots"]').getAttribute("content"), "noindex,nofollow");
    await text("Сведения не опубликованы");
  }
  await goto("/account");
  await text("Ваши подарки и творческие работы");
  for (const [width, height] of [[1440, 900], [768, 1024], [390, 844]]) {
    await page.setViewportSize({ width, height });
    for (const label of ["Обзор", "Мои работы", "Мои заказы", "Баланс и права", "Привязка MAX", "Конфиденциальность", "Настройки", "Мои данные"]) {
      await nav(label);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${label} overflow at ${width}px`);
    }
    await nav("Мои работы");
    await page.locator(".account-work-cover[src]").first().waitFor();
    if (width === 390) {
      await page.screenshot({ path: `${out}/works-mobile.png`, fullPage: true });
      const menu = getButton("Меню кабинета");
      await menu.focus();
      await page.keyboard.press("Enter");
      assert.equal(await menu.getAttribute("aria-expanded"), "true");
      await page.keyboard.press("Tab");
      assert.equal(await page.evaluate(() => document.activeElement?.textContent?.includes("Обзор")), true);
      await page.keyboard.press("Escape");
      assert.equal(await menu.getAttribute("aria-expanded"), "false");
      assert.ok(await menu.evaluate(element => element === document.activeElement));
    }
  }

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByLabel("Тип работы").selectOption("songs");
  await getButton("Открыть работу «Мелодия для близких»").click();
  await getButton("Открыть аудиоплеер").click();
  const playing = page.locator("audio");
  await playing.evaluate(audio => audio.play());
  const originalAudio = await playing.getAttribute("src");
  assert.match(originalAudio, /^\/api\/v1\/account\/works\/[a-f0-9-]+\/content$/);
  assert.equal((await page.request.get(base + originalAudio, { headers: { Range: "bytes=0-7" } })).status(), 206);
  assert.notEqual((await page.request.get(base + "/fixtures/media-private/test-tone.mp3")).headers()["content-type"], "audio/mpeg");

  const delayedTab = await context.newPage();
  let releaseResponse, capturedResponse;
  const release = new Promise(resolve => { releaseResponse = resolve; });
  const captured = new Promise(resolve => { capturedResponse = resolve; });
  await delayedTab.route("**/api/v1/account/works", async route => {
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    assert.ok((await response.json()).items.some(work => work.title === "Тёплые слова"));
    capturedResponse();
    await release;
    await route.fulfill({ response }).catch(() => {});
  }, { times: 1 });
  await delayedTab.goto(base + "/account/works");
  await captured;
  const otherTab = await context.newPage();
  await otherTab.goto(base + "/account/settings");
  await otherTab.getByRole("button", { name: "Выйти из аккаунта" }).click();
  await otherTab.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
  await page.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
  assert.equal(await page.locator("audio[src], video[src], img[src*='/account/works/']").count(), 0);
  assert.equal(await context.cookies().then(cookies => cookies.some(cookie => cookie.name === "wish_dev_session")), false);
  await signIn("guest@example.test", {}, otherTab);
  await otherTab.getByText("Гостевая открытка").first().waitFor();
  releaseResponse();
  await delayedTab.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
  assert.equal(await delayedTab.getByText("Тёплые слова", { exact: true }).count(), 0);
  assert.equal((await otherTab.request.get(base + originalAudio)).status(), 404);
  await delayedTab.close();
  await otherTab.getByRole("navigation", { name: "Личный кабинет" })
    .getByRole("link", { name: "Настройки", exact: true }).click();
  await otherTab.getByRole("button", { name: "Выйти из аккаунта" }).click();
  await otherTab.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
  await otherTab.close();

  await signIn("empty@example.test");
  await text("В галерее пока нет работ.");
  await deny("**/api/v1/account/entitlements", "account_data_unavailable", 503);
  await nav("Баланс и права");
  await text("Данные кабинета недоступны.");
  assert.equal(await page.locator(".account-grant").count(), 0);
  await getButton("Повторить загрузку").click();
  await text("Права на генерации пока отсутствуют.");
  await nav("Мои данные");
  await text("Запросов пока нет.");
  await nav("Привязка MAX");
  await getButton("Получить код привязки").click();
  await getButton("Подтвердить в TEST MAX").click();
  await text("Привязка недоступна из-за конфликта");
  assert.equal(await getButton("Подтвердить в Web").count(), 0);
  await context.clearCookies();
  await nav("Конфиденциальность");
  await page.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
  await text("Сессия закончилась.");
  assert.deepEqual(await page.evaluate(() => [Object.keys(localStorage), Object.keys(sessionStorage)]), [[], []]);
  assert.deepEqual(exceptions, []);
  assert.deepEqual(external, []);
  console.log("PASS: account-data routes, protected media, multi-tab isolation, OTP, MAX, Privacy, legal noindex and 1440/768/390 layouts.");
} finally {
  await browser.close();
}
