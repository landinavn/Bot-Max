import { chromium } from "playwright";
import assert from "node:assert/strict";

const base = process.env.BOTMAX_TEST_ORIGIN ?? "http://127.0.0.1:4173";
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
const external = [], errors = [];

try {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  await context.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === base) return route.continue();
    external.push(url.origin);
    return route.abort();
  });
  const page = await context.newPage();
  page.on("pageerror", error => errors.push(error.message));
  const button = name => page.getByRole("button", { name, exact: true });
  const text = name => page.getByText(name, { exact: true });
  const balance = async () => {
    const response = await page.request.get(base + "/api/v1/commerce/postcards");
    assert.ok(response.ok());
    return (await response.json()).available;
  };

  await page.goto(base + "/login");
  await page.getByLabel("Тестовый email").selectOption("empty@example.test");
  await button("Получить код").click();
  await button("Открыть тестовый ящик").click();
  await button("Вставить код").click();
  await button("Войти").click();
  await page.getByRole("link", { name: "Создать открытку TEST", exact: true }).click();
  await page.getByRole("heading", { name: "Выберите пакет открыток" }).waitFor();
  const before = await balance();
  await page.getByRole("radio", { name: /3 генерации/ }).check();
  const terms = button("Открыть условия TEST");
  if (await terms.isVisible()) {
    await terms.click();
    await button("Принять условия тестовой покупки").click();
    await button("Принять условия тестовой покупки").waitFor({ state: "hidden" });
  }
  const checkoutResponse = page.waitForResponse(response =>
    response.url() === base + "/api/v1/commerce/checkout" && response.request().method() === "POST");
  await button("Оформить TEST").click();
  const checkout = await (await checkoutResponse).json();
  assert.equal(checkout.payment_flow, "prodamus_mock");
  assert.equal(new URL(checkout.payment_url).hostname, "fixture.payform.invalid");
  await text("Ожидает подтверждения").waitFor();

  const returnRoute = "/account?checkout=" + encodeURIComponent("web-" + checkout.id);
  await page.goto(base + returnRoute);
  await text("Статус проверяется по уведомлению об оплате. Возврат с формы сам по себе права не начисляет.").waitFor();
  await text("Ожидает подтверждения").waitFor();
  assert.equal(await balance(), before);

  await button("Смоделировать потерю ответа").click();
  await page.getByRole("alert").getByText(/Ответ симулятора потерян/).waitFor();
  await button("Проверить статус оплаты").click();
  await text("Тестовая оплата подтверждена").waitFor();
  assert.equal(await balance(), before + 3);
  await page.reload();
  await text("Тестовая оплата подтверждена").waitFor();
  assert.equal(await balance(), before + 3);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  assert.deepEqual(external, []);
  assert.deepEqual(errors, []);
  console.log("PASS: returning to checkout leaves balance unchanged until settlement, then recovers once after loss of response.");
} finally {
  await browser.close();
}
