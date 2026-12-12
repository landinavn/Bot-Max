import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const origin = process.env.BOTMAX_TEST_ORIGIN ?? "http://127.0.0.1:4173";
const source = fileURLToPath(new URL("../../tests/fixtures/web-account-media/winter.webp", import.meta.url));
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? "/usr/bin/chromium",
  headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"],
});

async function authorizeTestDocuments(page) {
  await page.evaluate(async () => {
    const { csrf_token: csrf } = await fetch("/api/v1/auth/csrf").then(response => response.json());
    const { documents } = await fetch("/api/v1/account/privacy/documents").then(response => response.json());
    async function post(url, body) {
      const result = await fetch(url, { method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: JSON.stringify(body) });
      if (!result.ok) throw new Error(await result.text());
      return result.json();
    }
    for (const [permission, action] of [["terms_acceptance", "accept"], ["personal_data_processing", "grant"]]) {
      const { id, version, sha256 } = documents.find(item => item.permission === permission);
      const { challenge } = await post("/api/v1/account/privacy/challenge", {
        permission, action, document: { id, version, sha256 },
      });
      await post("/api/v1/account/privacy/decision", { challenge });
    }
  });
}

try {
  for (const [width, email] of [[390,"empty@example.test"], [1440,"guest@example.test"]]) {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    const unexpected = [], external = [];
    await page.route("**/*", route => {
      const target = new URL(route.request().url()).origin;
      if (target === origin) return route.continue();
      external.push(target);
      return route.abort();
    });
    page.on("pageerror", error => unexpected.push(error.message));
    const button = name => page.getByRole("button", { name, exact: true });
    await page.goto(origin + "/login");
    await page.getByLabel("Тестовый email").selectOption(email);
    await button("Получить код").click();
    await button("Открыть тестовый ящик").click();
    await button("Вставить код").click();
    await button("Войти").click();
    await page.getByRole("link", { name: "Создать открытку TEST", exact: true }).waitFor();
    await authorizeTestDocuments(page);
    await page.goto(origin + "/account?test=postcard&fulfillment=new");
    await button("Сохранить заказ").click();
    await page.getByText("Обработка фотографий · Открыть документ").click();
    await button("Подтверждаю").click();
    await page.getByLabel("Фото 1", { exact: true }).setInputFiles(source);
    await page.getByText("Загружено фото — 1. Обязательно для начала — 1.").waitFor();
    await button("Отправить заказ").click();
    await button("Выставить счёт").click();
    await button("Подтвердить TEST-оплату").click();
    await button("Начать выполнение").click();
    const link = page.getByRole("link", { name: "Скачать все кадры (ZIP)" });
    await link.waitFor({ timeout: 30000 });
    const archive = await page.request.get(new URL(await link.getAttribute("href"), origin).href);
    assert.equal(archive.status(), 200);
    assert.equal(archive.headers()["content-type"], "application/zip");
    await page.reload();
    await link.waitFor({ timeout: 20000 });
    assert.deepEqual(external, []);
    assert.deepEqual(unexpected, []);
    console.log(`Verified paid photosession, private ZIP, and order resume at ${width}px`);
    await page.close();
  }
} finally {
  await browser.close();
}
