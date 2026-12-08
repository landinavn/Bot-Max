import { chromium } from "playwright";
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const base = process.env.BOTMAX_TEST_ORIGIN ?? "http://127.0.0.1:4173";
const root = "/api/v1/commerce/editor";
const provider = process.env.WEB_POSTCARD_PROVIDER_TEST === "1";
const paid = process.env.WEB_CORE_PAID_TEST === "1";
const inline = process.env.WEB_CORE_INLINE_TEST === "1";
const output = process.env.WEB_UPLOAD_SCREENSHOT_DIR ?? "test-results/upload";
const images = ["postcard-tree.webp", "postcard-snow.webp"].map(name =>
  fileURLToPath(new URL("../../tests/fixtures/web-account-media/" + name, import.meta.url)));
const wishes = "Пусть в новом году будет больше света!\nСчастливой зимы! <b>TEST</b>";
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"] });
const emails = [paid || inline ? "new@example.test" : "empty@example.test", "guest@example.test", "studio@example.test"];
const external = [], invalid = [];

const button = (page, name) => page.getByRole("button", { name, exact: true });
async function login(page, email) {
  await page.goto(base + "/login");
  await page.getByLabel("Тестовый email").selectOption(email);
  await button(page, "Получить код").click();
  await button(page, "Открыть тестовый ящик").click();
  await button(page, "Вставить код").click();
  await button(page, "Войти").click();
  await page.getByRole("link", { name: "Создать открытку TEST", exact: true }).click();
}

async function purchase(page, width) {
  await page.getByRole("heading", { name: "Выберите пакет открыток" }).waitFor();
  await button(page, "Открыть условия TEST").click();
  await button(page, "Принять условия тестовой покупки").click();
  const orderResponse = page.waitForResponse(response => response.url().endsWith("/checkout") &&
    response.request().method() === "POST");
  await button(page, "Оформить TEST").click();
  const order = await (await orderResponse).json();
  assert.equal(order.package.amount_kopecks, 9900);
  assert.equal(new URL(order.payment_url).hostname, "fixture.payform.invalid");
  await page.getByText("Ожидает подтверждения", { exact: true }).waitFor();
  if (width === 1440) await page.screenshot({ path: output + "/checkout-desktop.png", fullPage: true });
  await button(page, "Подтвердить TEST-оплату").click();
  await page.getByText("Тестовая оплата подтверждена", { exact: true }).waitFor();
}

async function grants(page) {
  for (const name of ["Обработка данных для черновика", "Обработка фотографии", "Условия создания открытки"]) {
    const row = page.locator("details").filter({ has: page.locator("summary").filter({ hasText: new RegExp("^" + name + " ·") }) }).first();
    await row.locator("summary").click();
    await row.locator(".account-consent-text").first().waitFor();
    assert.match(await row.locator(".account-consent-text").first().textContent(), /Тестовый документ/);
    await button(row, "Подтвердить").click();
    await row.locator("summary").getByText(/подтверждено/).waitFor();
    assert.equal(await row.evaluate(node => node.open), false);
  }
}

async function fit(page, width) {
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
    `editor overflow at ${width}px`);
}

async function previewAccessibility(page, width) {
  const marker = page.getByLabel("Ваше пожелание");
  await marker.focus();
  const measured = await page.evaluate(() => {
    const field = document.activeElement;
    field.scrollIntoView({ block: "start" });
    const target = field.getBoundingClientRect();
    const header = document.querySelector(".header").getBoundingClientRect();
    const preview = document.querySelector(".account-postcard-preview");
    const paragraph = preview.querySelector("p");
    const rgb = value => value.match(/[0-9.]+/g).slice(0, 3).map(channel => {
      const c = Number(channel) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    const lum = value => rgb(value).reduce((sum, component, index) =>
      sum + component * [0.2126, 0.7152, 0.0722][index], 0);
    const colors = [lum(getComputedStyle(paragraph).color), lum(getComputedStyle(preview).backgroundColor)];
    return { contrast: (Math.max(...colors) + 0.05) / (Math.min(...colors) + 0.05),
      headerOverlap: header.bottom > target.top && header.top < target.bottom && header.bottom > 0,
      font: parseFloat(getComputedStyle(field).fontSize),
      consentTargets: [...document.querySelectorAll(".account-consent > summary")].map(summary =>
        summary.getBoundingClientRect().height) };
  });
  assert.equal(measured.headerOverlap, false, "Focused editor field is covered by the top menu");
  assert.ok(measured.contrast >= 4.5, "Postcard text contrast is below WCAG AA");
  assert.ok(measured.consentTargets.length === 3 && measured.consentTargets.every(height => height >= 44));
  if (width <= 767) assert.ok(measured.font >= 16);
  console.log(`Viewport ${width}: contrast ${measured.contrast.toFixed(2)}:1, focus unobstructed`);
}

try {
  await mkdir(output, { recursive: true });
  for (const [i, width] of (inline ? [1440] : [1440, 768, 390]).entries()) {
    const context = await browser.newContext({ viewport: { width, height: width === 390 ? 844 : 900 },
      reducedMotion: "reduce" });
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin === base) return route.continue();
      external.push(url.origin);
      return route.abort();
    });
    const page = await context.newPage();
    page.on("pageerror", error => invalid.push(error.message));
    await login(page, emails[i]);
    if (paid) await purchase(page, width);
    await button(page, "Создать открытку").click();
    await page.getByRole("heading", { name: "Новогодняя открытка" }).waitFor();
    let credit = (await (await page.request.get(base + root)).json()).available;
    const themeChoice = provider ? "winter" : "lights";
    await page.getByLabel("Оформление").selectOption(themeChoice);
    await button(page, "Создать черновик").click();
    await page.getByLabel("Чья фотография").selectOption("child");
    await page.getByText(/Для чужих фотографий/).waitFor();
    assert.equal(await button(page, "Показать документы").isEnabled(), false);
    await page.getByLabel("Чья фотография").selectOption("own");
    await button(page, "Показать документы").click();
    await grants(page);
    const input = page.getByLabel("Синтетическая фотография");
    if (width === 1440) {
      await input.setInputFiles({ name: "TEST.svg", mimeType: "image/svg+xml", buffer: Buffer.from("<svg/>") });
      await button(page, "Загрузить фото").click();
      await page.getByRole("alert").getByText("Выберите JPEG, PNG или WebP.").waitFor();
    }
    await input.setInputFiles(images[0]);
    await button(page, "Загрузить фото").click();
    const preview = page.getByAltText("Нормализованная фотография для открытки");
    await preview.evaluate(photo => photo.decode());
    assert.ok((await preview.getAttribute("src")).startsWith("blob:"));
    if (width === 768) {
      const old = (await (await page.request.get(base + root)).json()).latest;
      await button(page, "Заменить фото").click();
      await page.getByText(/Обработка фотографии · нужно решение/).waitFor();
      assert.equal(await preview.count(), 0);
      const oldPreview = await page.request.get(`${base}${root}/${old.id}/photo/${old.slot}/preview`);
      assert.equal(oldPreview.status(), 409);
      if (provider) {
        await page.getByText("Отзыв согласия для ранее загруженных фото").click();
        const previous = page.getByText("Фото 1", { exact: true });
        await previous.click();
        const previousScope = page.locator("details").filter({ has: previous }).last();
        const revoked = page.waitForResponse(response => response.url().endsWith("/withdraw") && response.ok());
        await previousScope.getByRole("button", { name: "Отозвать", exact: true }).first().click();
        await revoked;
      }
      await grants(page);
      await input.setInputFiles(images[1]);
      await button(page, "Загрузить фото").click();
      await preview.evaluate(photo => photo.decode());
    }
    await page.getByLabel("Ваше пожелание").fill(wishes);
    await button(page, "Сохранить пожелание").click();
    const phrase = page.locator(".account-postcard-preview p");
    await phrase.waitFor();
    assert.equal(await phrase.textContent(), wishes);
    assert.equal(await phrase.locator("b").count(), 0);
    await previewAccessibility(page, width);
    await fit(page, width);
    if (width === 1440) await page.screenshot({ path: output + "/editor-desktop.png", fullPage: true });
    if (width === 390) await page.screenshot({ path: output + "/editor-mobile.png", fullPage: true });

    if (inline && i === 0) {
      assert.equal(credit, 0);
      await button(page, "Условия покупки пакета").click();
      await button(page, "Принять условия покупки пакета").click();
      const issued = page.waitForResponse(response => response.url().endsWith("/checkout")
        && response.request().method() === "POST");
      await button(page, "Оформить пакет").click();
      const order = await (await issued).json();
      assert.equal(order.package.amount_kopecks, 9900);
      const target = new URL("/account", base);
      target.searchParams.set("checkout", "web-" + order.id);
      await page.goto(target.href);
      await page.waitForFunction(expected => document.querySelector("textarea")?.value === expected, wishes);
      assert.equal((await (await page.request.get(base + root)).json()).available, 0);
      await button(page, "Подтвердить TEST-оплату").click();
      await page.getByText("Оплата подтверждена. Фото и пожелание сохранены.").waitFor();
      assert.equal(await page.getByLabel("Ваше пожелание").inputValue(), wishes);
      await page.goto(base + "/account/orders");
      const saved = page.getByText(`Новогодняя открытка · ${themeChoice === "winter" ? "Морозное утро" : "Тепло зимних огней"}`, { exact: true });
      await saved.click();
      await page.getByRole("link", { name: "Открыть в редакторе", exact: true }).click();
      await page.getByText("Оплата подтверждена. Фото и пожелание сохранены.").waitFor();
      assert.equal(await page.getByLabel("Ваше пожелание").inputValue(), wishes);
      credit = 1;
    } else {
      await page.reload();
      await button(page, "Создать открытку").click();
    }
    await page.waitForFunction(expected => document.querySelector("textarea")?.value === expected, wishes);
    const started = page.waitForResponse(response => response.url().endsWith("/start") && response.status() === 202);
    await button(page, credit ? "Подтвердить и создать открытку" : "Создать бесплатно").click();
    const queued = await (await started).json();
    await page.close();

    const next = await context.newPage();
    next.on("pageerror", error => invalid.push(error.message));
    await next.goto(base + "/account?test=postcard");
    await button(next, "Создать открытку").click();
    await next.getByText("Открытка готова", { exact: true }).waitFor();
    await next.getByText("Доступные генерации:").getByText(String(Math.max(credit - 1, 0)), { exact: true }).waitFor();
    await next.getByRole("link", { name: "Открыть «Мои работы»" }).click();
    const theme = themeChoice === "winter" ? "Морозное утро" : "Тепло зимних огней";
    await button(next, `Открыть работу «Новогодняя открытка · ${theme}»`).click();
    await next.getByRole("timer").waitFor();
    assert.match(await next.getByRole("timer").textContent(), /^\d{2}:\d{2}:\d{2}$/);
    await next.getByText(/Скачайте и сохраните работу до .* МСК/).waitFor();
    const work = next.locator("dialog img");
    await work.evaluate(photo => photo.decode());
    assert.equal(await work.evaluate(photo => photo.naturalWidth), provider ? 1024 : 720);
    if (provider) {
      const file = next.waitForEvent("download");
      await next.getByRole("link", { name: "Скачать открытку" }).click();
      const download = await file;
      assert.equal(download.suggestedFilename(), "postcard.webp");
      assert.equal(await download.failure(), null);
    }
    await fit(next, width);
    if (width === 390) {
      await next.screenshot({ path: output + "/editor-result.png" });
      const access = await work.getAttribute("src");
      const second = await context.newPage();
      await second.goto(base + "/account/settings");
      await button(second, "Выйти из аккаунта").click();
      await second.getByLabel("Тестовый email").waitFor();
      await login(second, emails[0]);
      await next.getByRole("heading", { name: "Войти в личный кабинет" }).waitFor();
      assert.equal(await next.locator("dialog[open]").count(), 0);
      assert.equal((await next.request.get(base + access)).status(), 404);
      assert.equal((await next.request.get(`${base}${root}/${queued.id}/photo/${queued.slot}/preview`)).status(), 404);
    }
    await context.close();
    console.log(`Upload, custom text, reopen, background completion and gallery verified at ${width}px`);
  }
  assert.deepEqual(external, []);
  assert.deepEqual(invalid, []);
} finally {
  await browser.close();
}
