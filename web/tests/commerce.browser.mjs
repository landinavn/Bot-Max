import { chromium } from "playwright";
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";

const base = "http://127.0.0.1:4173";
const out = process.env.WEB_COMMERCE_SCREENSHOT_DIR ?? "test-results/commerce";
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
const external = [], errors = [];
const accounts = ["empty@example.test", "guest@example.test", "studio@example.test"];

async function signIn(page, email) {
  await page.goto(base + "/login");
  await page.getByLabel("Тестовый email").selectOption(email);
  const button = name => page.getByRole("button", { name, exact: true });
  await button("Получить код").click();
  await button("Открыть тестовый ящик").click();
  await button("Вставить код").click();
  await button("Войти").click();
  await page.getByRole("link", { name: "Создать открытку TEST", exact: true }).click();
  await page.getByRole("heading", { name: "Выберите пакет открыток" }).waitFor();
}

try {
  await mkdir(out, { recursive: true });
  for (const [index, width] of [1440, 768, 390].entries()) {
    const context = await browser.newContext({ viewport: { width, height: width === 390 ? 844 : 900 },
      reducedMotion: "reduce" });
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin === base) return route.continue();
      external.push(url.origin);
      return route.abort();
    });
    const page = await context.newPage();
    page.on("pageerror", error => errors.push(error.message));
    const button = name => page.getByRole("button", { name, exact: true });
    const text = (name, scope = page) => scope.getByText(name, { exact: true }).first();
    const snapshot = (name, fullPage = true) => page.screenshot({ path: `${out}/${name}.png`, fullPage });
    const fit = async () => assert.ok(await page.evaluate(() =>
      document.documentElement.scrollWidth <= window.innerWidth + 1), `horizontal overflow at ${width}px`);
    await signIn(page, accounts[index]);
    const summary = await page.request.get(base + "/api/v1/commerce/postcards");
    const before = (await summary.json()).available;
    assert.equal(await page.getByRole("radio").count(), 4);
    await page.getByRole("radio", { name: /3 генерации/ }).check();
    await button("Открыть условия TEST").click();
    await button("Принять условия тестовой покупки").click();
    await button("Принять условия тестовой покупки").waitFor({ state: "hidden" });
    await fit();
    if (width === 1440) await snapshot("commerce-packages");
    await button("Оформить TEST").click();
    await text("Ожидает подтверждения").waitFor();
    if (width === 1440) {
      const { checkout } = await (await page.request.get(base + "/api/v1/commerce/checkout")).json();
      const returning = await context.newPage();
      const orderApi = base + "/api/v1/commerce/checkout/" + checkout.id;
      let paymentUrl = "https://prodamus-form.example.test/payment/synthetic";
      await returning.route(orderApi, route => route.fulfill({ json: {
        ...checkout, payment_flow: "prodamus", simulator: null, payment_url: paymentUrl,
      } }));
      await returning.goto(base + "/account?checkout=web-" + checkout.id);
      const pay = returning.getByRole("link", { name: "Перейти к оплате" });
      await pay.waitFor();
      assert.equal(await pay.getAttribute("href"), paymentUrl);
      await returning.getByText("Возврат с формы сам по себе права не начисляет.", { exact: false }).waitFor();
      paymentUrl = "javascript:void(0)";
      await returning.reload();
      await returning.getByRole("heading", { name: "Оплата пакета" }).waitFor();
      assert.equal(await pay.count(), 0);
      await returning.close();
    }
    await fit();
    if (width === 1440) await snapshot("commerce-payment");
    if (width === 768) {
      await button("Смоделировать потерю ответа").click();
      await page.getByRole("alert").getByText(/Ответ симулятора потерян/).waitFor();
      await button("Проверить статус оплаты").click();
    } else {
      await button("Подтвердить TEST-оплату").click();
    }
    await text("Тестовая оплата подтверждена").waitFor();
    await button("Перейти к созданию").click();
    await page.getByText("Доступные генерации:").getByText(String(before + 3), { exact: true }).waitFor();
    await page.getByLabel("Оформление").selectOption("lights");
    await page.getByLabel("Синтетическое фото").selectOption("paper");
    await page.getByLabel("Тестовое пожелание").selectOption("snow");
    await fit();
    if (width === 390) await snapshot("commerce-editor");
    await button("Сохранить черновик").click();
    const permissionNames = ["Обработка данных для черновика", "Обработка тестового фото", "Условия создания открытки"];
    for (const name of permissionNames) {
      const row = page.locator("details").filter({ hasText: name });
      await row.locator("summary").click();
      await row.getByRole("button", { name: "Подтвердить", exact: true }).click();
      await row.locator("summary").getByText(/подтверждено/).waitFor();
    }
    await button("Начать генерацию TEST").click();
    await text("Открытка готова").waitFor();
    await page.getByText("Доступные генерации:").getByText(String(before + 2), { exact: true }).waitFor();
    await page.getByRole("link", { name: "Открыть «Мои работы»", exact: true }).click();
    const title = "Новогодняя открытка · Тепло зимних огней";
    await button(`Открыть работу «${title}»`).click();
    const media = page.locator("dialog img");
    await media.evaluate(image => image.decode());
    const mediaURL = await media.getAttribute("src");
    assert.equal((await page.request.get(base + mediaURL)).status(), 200);
    await fit();
    if (width === 390) await snapshot("commerce-result", false);

    if (width === 390) {
      const second = await context.newPage();
      await second.goto(base + "/account/settings");
      await second.getByRole("button", { name: "Выйти из аккаунта", exact: true }).click();
      await second.getByLabel("Тестовый email").waitFor();
      await signIn(second, accounts[0]);
      await page.getByRole("heading", { name: "Войти в личный кабинет", exact: true }).waitFor();
      assert.equal(await page.locator("dialog[open]").count(), 0);
      assert.equal((await page.request.get(base + mediaURL)).status(), 404);
    }
    await context.close();
    console.log(`TEST checkout, confirmation, ledger and image passed at ${width}px`);
  }
  assert.deepEqual(external, []);
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
