import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const base = process.env.WEB_TEST_URL ?? 'http://127.0.0.1:4173';
const max = 'https://max.ru/se14596751_1_bot';
const counter = 114800673;
const tag = 'https://mc.yandex.ru/metrika/tag.js';
const goals = {
  '/animation': 'max_click_animation',
  '/cartoons': 'max_click_cartoons',
  '/custom-order': 'max_click_custom_order',
  '/ded-moroz': 'max_click_ded_moroz',
  '/multstudio': 'max_click_multstudio',
  '/musical-postcards': 'max_click_musical_postcards',
  '/photosessions': 'max_click_photosessions',
  '/photosessions/new-year': 'max_click_photosessions_new_year',
  '/postcards': 'max_click_postcards',
  '/songs': 'max_click_songs',
  '/vision-board': 'max_click_vision_board',
};

const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH ?? '/usr/bin/chromium',
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
});

async function isolatedContext() {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const tagRequests = [];
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin === base) return route.continue();
    if (url.href === tag) {
      tagRequests.push(url.href);
      return route.fulfill({ contentType: 'application/javascript', body: '/* Synthetic Metrika */' });
    }
    if (url.origin + url.pathname === max) return route.fulfill({ body: 'Synthetic MAX' });
    return route.abort();
  });
  return { context, tagRequests };
}

async function clickToMax(context, link, start) {
  const [popup] = await Promise.all([context.waitForEvent('page'), link.click()]);
  try {
    await popup.waitForURL(url => url.origin + url.pathname === max);
    assert.equal(new URL(popup.url()).searchParams.get('start'), start);
  } finally {
    await popup.close();
  }
}

const commands = page => page.evaluate(() => window.ym?.a ?? []);
const mainLink = page => page.locator('main a[data-max]').first();

async function waitForMetrika(page) {
  await page.waitForFunction(() => window.ym?.a?.some(command => command[1] === 'init'));
  await page.waitForLoadState('networkidle');
}

try {
  const denied = await isolatedContext();
  const refused = await denied.context.newPage();
  await refused.goto(base + '/ded-moroz?yclid=12345678');
  const prompt = refused.getByRole('region', { name: 'Настройки аналитики' });
  await prompt.waitFor();
  await clickToMax(denied.context, mainLink(refused), 'site_yandex_paid--ded-moroz');
  assert.equal(denied.tagRequests.length, 0);
  assert.deepEqual(await commands(refused), []);

  await prompt.getByRole('button', { name: 'Отключить', exact: true }).click();
  await prompt.waitFor({ state: 'hidden' });
  await refused.goto(base + '/postcards');
  await clickToMax(denied.context, mainLink(refused), 'site_direct--postcards');
  assert.equal(denied.tagRequests.length, 0);
  assert.deepEqual(await commands(refused), []);
  await denied.context.close();

  const accepted = await isolatedContext();
  const page = await accepted.context.newPage();
  await page.goto(base + '/ded-moroz?yclid=12345678&email=synthetic%40example.test#private-text');
  await page.getByRole('button', { name: 'Разрешить аналитику', exact: true }).click();
  await waitForMetrika(page);
  assert.equal(accepted.tagRequests.length, 1);
  assert.equal(new URL(page.url()).search, '?yclid=12345678');
  assert.equal(new URL(page.url()).hash, '');
  assert.deepEqual(await commands(page), [[counter, 'init', {
    clickmap: false,
    trackLinks: false,
    webvisor: false,
    ecommerce: false,
    disableYtm: true,
  }]]);

  for (const [path, goal] of Object.entries(goals)) {
    await page.goto(base + path, { referer: base + '/ded-moroz' });
    await waitForMetrika(page);
    const destination = path.slice(1).replace('photosessions/new-year', 'photosessions-new-year');
    await clickToMax(accepted.context, mainLink(page), 'site_yandex_paid--' + destination + '--12345678');
    assert.deepEqual((await commands(page)).filter(command => command[1] === 'reachGoal'), [
      [counter, 'reachGoal', 'max_click'],
      [counter, 'reachGoal', goal],
    ], path);
  }

  await page.goto(base + '/', { referer: base + '/ded-moroz' });
  await waitForMetrika(page);
  const generalLink = page.locator('main a[data-max=""]').first();
  await clickToMax(accepted.context, generalLink, 'site_yandex_paid--general--12345678');
  assert.deepEqual((await commands(page)).filter(command => command[1] === 'reachGoal'), [
    [counter, 'reachGoal', 'max_click'],
  ]);
  await generalLink.dispatchEvent('auxclick', { button: 1 });
  assert.deepEqual((await commands(page)).filter(command => command[1] === 'reachGoal'), [
    [counter, 'reachGoal', 'max_click'],
    [counter, 'reachGoal', 'max_click'],
  ]);

  await page.goto(base + '/legal/cookies');
  await waitForMetrika(page);
  await page.getByText('Аналитика разрешена.').waitFor();
  const requestsBeforeWithdrawal = accepted.tagRequests.length;
  await Promise.all([
    page.waitForNavigation(),
    page.getByRole('button', { name: 'Отключить', exact: true }).click(),
  ]);
  await page.getByText('Аналитика выключена.').waitFor();
  assert.equal(await page.evaluate(() => sessionStorage.getItem('wish:attribution')), null);
  await page.goto(base + '/ded-moroz');
  await clickToMax(accepted.context, mainLink(page), 'site_direct--ded-moroz');
  assert.deepEqual(await commands(page), []);
  assert.equal(accepted.tagRequests.length, requestsBeforeWithdrawal);
  const familyVisit = await isolatedContext();
  const family = await familyVisit.context.newPage();
  await family.goto(base + '/ded-moroz/#family');
  await family.getByRole('button', { name: 'Разрешить аналитику', exact: true }).click();
  await waitForMetrika(family);
  assert.equal(new URL(family.url()).hash, '#family');
  await clickToMax(familyVisit.context, family.locator('#family a[data-max]'), 'site_direct--ded-moroz-family');
  await familyVisit.context.close();
  const organic = await isolatedContext();
  const landing = await organic.context.newPage();
  await landing.goto(base + '/vision-board', { referer: 'https://www.google.com/search?q=synthetic' });
  await landing.getByRole('button', { name: 'Разрешить аналитику', exact: true }).click();
  await waitForMetrika(landing);
  await clickToMax(organic.context, mainLink(landing), 'site_google_organic--vision-board');
  assert.deepEqual((await commands(landing)).filter(command => command[1] === 'reachGoal'), [
    [counter, 'reachGoal', 'max_click', { traffic_source: 'google_organic' }],
    [counter, 'reachGoal', 'max_click_vision_board', { traffic_source: 'google_organic' }],
  ]);
  await organic.context.close();
  const anonymous = await isolatedContext();
  const referral = await anonymous.context.newPage();
  for (const [referer, source] of [
    ['https://yandex.ru/search/?text=synthetic', 'yandex_organic'],
    ['https://example.org/referrer?ignored=private', 'other'],
  ]) {
    await referral.goto(base + '/ded-moroz', { referer });
    await clickToMax(anonymous.context, mainLink(referral), 'site_' + source + '--ded-moroz');
  }
  assert.equal(anonymous.tagRequests.length, 0);
  await anonymous.context.close();
  console.log('PASS: consent, refusal and withdrawal, direct MAX links, release counter and all 12 goals and organic attribution (no live requests)');
} finally {
  await browser.close();
}
