// The market modules against the mock API: levels & indicators, economic calendar, daily
// reports and the audit log (incl. the no-permission state for non-admins).
import AxeBuilder from '@axe-core/playwright';
import { expect, test } from '@playwright/test';

/** Open a page in mock mode and collect console errors. */
async function open(page, path) {
  const errors = [];
  page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
  page.on('pageerror', (e) => errors.push(e.message));
  const sep = path.includes('?') ? '&' : '?';
  await page.goto(`${path}${sep}mock=1`);
  return errors;
}

async function expectNoHorizontalScroll(page) {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
}

test('levels: ladder around the live price, pivots, indicator tabs', async ({ page }) => {
  const errors = await open(page, '/levels.html');
  const rungs = page.locator('[data-ladder] .rung');
  await expect(rungs.first()).toBeVisible();
  expect(await rungs.count()).toBeGreaterThan(2);
  await expect(page.locator('[data-ladder] .rung-now')).toBeVisible();
  await expect(page.locator('[data-ladder] .rung-now-price')).toHaveText(/^\d{4}\.\d{2}$/);
  await expect(page.locator('.rung[data-nearest="above"]')).toHaveCount(1);
  await expect(page.locator('.rung[data-nearest="below"]')).toHaveCount(1);
  await expect(page.locator('[data-q="above-dist"]')).toHaveText(/\+\$\d/);
  await expect(page.locator('[data-q="below-dist"]')).toHaveText(/-\$\d/);

  // Pivots: R3…S3 for both periods, and where the price sits.
  await expect(page.locator('.lv-pivots tbody tr')).toHaveCount(7);
  await expect(page.locator('.lv-pivots thead th')).toHaveCount(3);
  await expect(page.locator('.lv-pivot-notes li')).toHaveCount(2);

  // Another timeframe reloads the ladder.
  const d1 = page.locator('[data-level-tf] button[data-tf="D1"]');
  await d1.click();
  await expect(d1).toHaveAttribute('aria-pressed', 'true');
  await expect(rungs.first()).toBeVisible();

  // Indicator tabs: arrow keys move the selection; the panel shows EMA, RSI, ATR readings.
  const h1 = page.locator('#ind-tab-H1');
  await expect(h1).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('[data-ind-panel] .ind-group')).toHaveCount(3);
  await expect(page.locator('[data-ind-panel]')).toContainText('RSI 14');
  await h1.focus();
  await page.keyboard.press('ArrowLeft'); // RTL: the next tab is to the left
  await expect(page.locator('#ind-tab-H4')).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('#ind-tab-H4')).toBeFocused();
  await expect(page.locator('[data-ind-asof]')).toContainText('H4');

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
});

test('calendar: countdown, day groups, impact and country filters, ranges', async ({ page }) => {
  const errors = await open(page, '/calendar.html');
  await expect(page.locator('.cal-countdown')).toHaveText(/\d{2}:\d{2}:\d{2}/);
  await expect(page.locator('[data-news-filter]')).toContainText('30');
  const rows = page.locator('.cal-ev');
  await expect(rows.first()).toBeVisible();
  expect(await page.locator('tbody[data-day]').count()).toBeGreaterThan(1);

  // Actual vs forecast is labelled when both exist.
  await expect(page.locator('.cal-cmp').first()).toBeVisible();

  // Impact chip off → no high-impact rows; back on → they return.
  const high = page.locator('[data-impact-chips] .chip[data-impact="high"]');
  await high.click();
  await expect(high).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('.cal-ev[data-impact="high"]')).toHaveCount(0);
  await high.click();
  expect(await page.locator('.cal-ev[data-impact="high"]').count()).toBeGreaterThan(0);

  // Country filter.
  await page.locator('[data-country]').selectOption('USD');
  const countries = await page.locator('.cal-ev .cal-ccy').allTextContents();
  expect(countries.length).toBeGreaterThan(0);
  expect(new Set(countries)).toEqual(new Set(['USD']));
  await page.locator('[data-country]').selectOption('');

  // Today only: one day group.
  await page.locator('[data-range-value="today"]').click();
  await expect(page.locator('[data-range-value="today"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('[data-agenda]')).not.toHaveAttribute('aria-busy', 'true');
  expect(await page.locator('tbody[data-day]').count()).toBeLessThanOrEqual(1);

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
});

test('reports: archive, reader with facts, generate, live report', async ({ page }) => {
  const errors = await open(page, '/reports.html');
  const items = page.locator('.rp-item');
  await expect(items.first()).toBeVisible();
  expect(await items.count()).toBeGreaterThan(20);
  await expect(items.first()).toHaveAttribute('aria-current', 'true');
  await expect(page.locator('[data-report-text] p').first()).toBeVisible();
  await expect(page.locator('.rp-frames tbody tr')).toHaveCount(3);

  // Pick an older report: the reader and the URL follow.
  const second = items.nth(1);
  const day = await second.getAttribute('data-day');
  await second.click();
  await expect(second).toHaveAttribute('aria-current', 'true');
  await expect(page).toHaveURL(new RegExp(`day=${day}`));

  // Admin: build today's report now.
  await page.locator('[data-generate]').click();
  await expect(page.locator('[data-announce]')).not.toBeEmpty();
  await expect(items.first()).toHaveAttribute('aria-current', 'true');

  // A report pushed over the socket goes to the top of the archive.
  await page.evaluate(() =>
    globalThis.__mockBroadcast('report.daily', 'system', {
      day: '2030-01-02',
      created_at: '2030-01-02T05:00:00Z',
      text: 'تقرير الذهب الصباحي — السعر 2650.00',
      source: 'template',
      data: { price: 2650 },
    }),
  );
  await expect(items.first()).toHaveAttribute('data-day', '2030-01-02');

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
});

test('audit: entries, kill switch preset, payload, filters', async ({ page }) => {
  const errors = await open(page, '/audit.html');
  const rows = page.locator('.au-row');
  await expect(rows.first()).toBeVisible();
  expect(await rows.count()).toBeGreaterThan(10);

  await page.locator('[data-presets] .chip[data-preset="kill_switch"]').click();
  await expect(page.locator('[data-presets] .chip[data-preset="kill_switch"]')).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page).toHaveURL(/entity=system/);
  await expect(page).toHaveURL(/entity_id=kill_switch/);
  await expect(rows).toHaveCount(5);
  for (const entity of await rows.evaluateAll((els) => els.map((e) => e.dataset.entity))) {
    expect(entity).toBe('system');
  }
  await expect(rows.first()).toContainText('kill_switch');

  // Expand a payload.
  const toggle = rows.first().locator('.au-toggle');
  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(page.locator('.au-detail:not([hidden])').first()).toContainText('closed');

  // Filter by action from the toolbar, then clear.
  await page.locator('[data-reset]').click();
  await page.locator('#au-action').fill('auth.login_failed');
  await page.locator('[data-filters] button[type="submit"]').click();
  await expect(rows).toHaveCount(2);
  await page.locator('[data-reset]').click();
  await expect.poll(() => rows.count()).toBeGreaterThan(10);

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
});

test('audit: a non-admin sees a clear no-permission state', async ({ page }) => {
  await page.route('**/mocks/me.json', (route) =>
    route.fulfill({
      json: {
        id: 'u-2',
        email: 'viewer@example.com',
        role: 'user',
        two_factor_enabled: false,
        disclaimer_accepted: true,
      },
    }),
  );
  const errors = await open(page, '/audit.html');
  await expect(page.locator('[data-denied]')).toBeVisible();
  await expect(page.locator('[data-log]')).toBeHidden();
  await expect(page.locator('.au-row')).toHaveCount(0);
  expect(errors).toEqual([]);
});

// The Arabic/light pass is in a11y.spec.js; this covers English + dark on the same pages.
for (const path of ['/levels.html', '/calendar.html', '/reports.html', '/audit.html']) {
  test(`axe: ${path} (en, dark)`, async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('lang', 'en');
      localStorage.setItem('theme', 'dark');
    });
    const errors = await open(page, path);
    await page.waitForLoadState('networkidle');
    await page.waitForTimeout(600);
    await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
    await expectNoHorizontalScroll(page);
    expect(errors).toEqual([]); // checked before axe injects its own script and styles
    const results = await new AxeBuilder({ page }).analyze();
    const serious = results.violations
      .filter((v) => ['serious', 'critical'].includes(v.impact))
      .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`);
    expect(serious).toEqual([]);
  });
}
