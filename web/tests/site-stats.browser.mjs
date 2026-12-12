import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const base = process.env.WEB_TEST_URL ?? 'http://127.0.0.1:4173';
const endpoint = `${base}/api/public/site-stats`;
const max = 'https://max.ru/se14596751_1_bot';
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH ?? '/usr/bin/chromium', args: ['--no-sandbox'] });
const context = await browser.newContext({ userAgent: 'Mozilla/5.0 Chrome/136.0.0.0 Safari/537.36', viewport: { width: 390, height: 844 } });
const events = [];
let providerRequests = 0;
try {
  await context.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.href === endpoint) {
      assert.equal(request.method(), 'POST');
      assert.equal(request.headers().origin, base);
      assert.equal(request.headers().referer, undefined);
      assert.equal(request.headers().cookie, undefined);
      events.push(request.postDataJSON());
      return route.fulfill({ status: 204 });
    }
    if (url.origin === base) return route.continue();
    if (url.origin + url.pathname === max) return route.fulfill({ body: 'Synthetic MAX' });
    if (url.hostname === 'mc.yandex.ru') providerRequests++;
    return route.abort();
  });
  await context.addCookies([{ name: 'synthetic', value: 'do_not_forward', url: base }]);
  const page = await context.newPage();
  await page.addInitScript(() => {
    Object.defineProperty(document, 'prerendering', { configurable: true, value: true });
  });
  const known = { page: 'ded-moroz', source: 'yandex_paid', campaign: 'ded_moroz_2026' };
  await page.goto(`${base}/ded-moroz/?utm_source=yandex_direct&utm_medium=cpc&utm_campaign=ded_moroz_2026&yclid=98765`);
  await page.getByRole('button', { name: 'Отключить', exact: true }).waitFor();
  assert.deepEqual(events, []);
  const firstOpen = page.waitForResponse(response => response.url() === endpoint);
  await page.evaluate(() => {
    Object.defineProperty(document, 'prerendering', { value: false });
    document.dispatchEvent(new Event('prerenderingchange'));
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await firstOpen;
  await page.getByRole('button', { name: 'Отключить', exact: true }).click();
  const link = page.locator('main a[data-max]').first();
  const [popup] = await Promise.all([context.waitForEvent('page'), link.click()]);
  await popup.waitForURL(url => url.origin + url.pathname === max);
  assert.equal(new URL(popup.url()).searchParams.get('start'), 'site_yandex_paid--ded-moroz');
  await popup.close();
  assert.deepEqual(events, [{ ...known, event: 'open', target: '' }, { ...known, event: 'max', target: 'ded-moroz' }]);
  assert.equal(providerRequests, 0);
  assert.deepEqual(await page.evaluate(() => Object.entries(sessionStorage)), [['wish:site-source', 'yandex_paid']]);

  await page.goto(`${base}/songs/`, { referer: `${base}/ded-moroz/` });
  const nextOpen = page.waitForResponse(response => response.url() === endpoint);
  await page.evaluate(() => {
    Object.defineProperty(document, 'prerendering', { value: false });
    document.dispatchEvent(new Event('prerenderingchange'));
  });
  await nextOpen;
  assert.deepEqual(events.at(-1), { page: 'songs', source: 'yandex_paid', campaign: 'none', event: 'open', target: '' });
  assert.match(await page.locator('main a[data-max]').first().getAttribute('href'), /start=site_yandex_paid--songs$/);

  await page.goto(`${base}/postcards/?utm_campaign=alice_12345&yclid=98765`, { referer: 'https://google.com/private/query' });
  const counted = page.waitForResponse(response => response.url() === endpoint);
  await page.evaluate(() => {
    Object.defineProperty(document, 'prerendering', { value: false });
    document.dispatchEvent(new Event('prerenderingchange'));
  });
  await counted;
  assert.deepEqual(events.at(-1), { page: 'postcards', source: 'yandex_paid', campaign: 'other', event: 'open', target: '' });
  await page.goto(`${base}/account/`);
  assert.equal(events.length, 4);
  console.log('PASS: aggregate events without consent, prerender suppression, bounded payload and private-route exclusion');
} finally { await browser.close(); }
