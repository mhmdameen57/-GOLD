// Acceptance tests for the frontend foundation (P4-A), run against the component gallery in mock mode.
import { expect, test } from '@playwright/test';

const GALLERY = '/dev/components.html?mock=1';

/** Collect console errors, page errors and CSP violations; assert none at the end. */
function watchErrors(page) {
  const errors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') errors.push(`console: ${msg.text()}`);
  });
  page.on('pageerror', (err) => errors.push(`pageerror: ${err.message}`));
  return errors;
}

async function openGallery(page) {
  await page.goto(GALLERY);
  await expect(page.locator('app-shell .topbar')).toBeVisible();
  await expect(page.locator('signal-card').first()).toBeVisible();
  await expect(page.locator('price-chart .chart-last')).not.toHaveText('—');
}

test('loads with no console errors or CSP violations', async ({ page }) => {
  const errors = watchErrors(page);
  await openGallery(page);
  await page.waitForTimeout(1500); // let live ticks flow
  expect(errors).toEqual([]);
});

test('Arabic RTL by default, switches to English LTR and back', async ({ page, isMobile }) => {
  await openGallery(page);
  const html = page.locator('html');
  await expect(html).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('h1')).toHaveText('معرض المكوّنات');

  if (!isMobile) {
    // Sidebar sits on the inline-start side: right in RTL.
    const nav = await page.locator('#app-nav').boundingBox();
    const main = await page.locator('#main').boundingBox();
    expect(nav.x).toBeGreaterThan(main.x);
  }

  await page.getByRole('button', { name: 'Switch to English' }).click();
  await expect(html).toHaveAttribute('dir', 'ltr');
  await expect(html).toHaveAttribute('lang', 'en');
  await expect(page.locator('h1')).toHaveText('Component gallery');
  await expect(page.locator('signal-card').first()).toContainText(/Buy|Sell/);

  // Preference persists across reloads.
  await page.reload();
  await expect(html).toHaveAttribute('dir', 'ltr');
  await page.getByRole('button', { name: 'التبديل إلى العربية' }).click();
  await expect(html).toHaveAttribute('dir', 'rtl');
});

test('prices keep Latin digits in Arabic', async ({ page }) => {
  await openGallery(page);
  const text = await page.locator('signal-card').first().innerText();
  expect(text).toMatch(/\d{4}\.\d{2}/);
  expect(text).not.toMatch(/[٠-٩]/);
});

test('theme toggle switches palette and persists', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'light' });
  await openGallery(page);
  const bg = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  const light = await bg();
  await page.getByRole('button', { name: 'التبديل إلى الوضع الليلي' }).click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  expect(await bg()).not.toBe(light);
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
});

test('kill switch: confirm dialog, activation, toast, and resume', async ({ page }) => {
  await openGallery(page);
  const button = page.locator('.topbar kill-switch button');
  await button.click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  // Danger dialogs focus "cancel" first so Enter doesn't halt trading by accident.
  await expect(dialog.getByRole('button', { name: 'إلغاء' })).toBeFocused();
  await dialog.getByRole('checkbox').check();
  await dialog.getByRole('button', { name: 'إيقاف الآن' }).click();
  await expect(dialog).toBeHidden();
  await expect(page.locator('.topbar kill-switch')).toHaveAttribute('data-active', '');
  await expect(button).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('app-toast .toast').first()).toContainText('تم إيقاف التداول');

  // Esc cancels without changing state; focus returns to the button.
  await button.click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(button).toBeFocused();
  await expect(page.locator('.topbar kill-switch')).toHaveAttribute('data-active', '');

  await button.click();
  await page.getByRole('dialog').getByRole('button', { name: 'استئناف' }).click();
  await expect(page.locator('.topbar kill-switch')).not.toHaveAttribute('data-active', '');
});

test('data table: search, sort, paging and states', async ({ page }) => {
  await openGallery(page);
  const table = page.locator('data-table');
  const rows = table.locator('tbody tr');
  await expect(rows).toHaveCount(4); // page-size=4 of 6 signals
  await expect(table.locator('.table-footer')).toContainText('صفحة 1 من 2');

  await table.getByRole('button', { name: 'التالي' }).click();
  await expect(rows).toHaveCount(2);

  await table.getByRole('searchbox').fill('بيع');
  await expect(rows).toHaveCount(2);
  await table.getByRole('searchbox').fill('');

  const entryHeader = table.locator('th', { hasText: 'الدخول' });
  await entryHeader.getByRole('button').click();
  await expect(entryHeader).toHaveAttribute('aria-sort', 'ascending');
  const first = Number(await rows.nth(0).locator('td').nth(3).innerText());
  const second = Number(await rows.nth(1).locator('td').nth(3).innerText());
  expect(first).toBeLessThanOrEqual(second);

  await page.locator('[data-table-states] [data-state="empty"]').click();
  await expect(table).toContainText('لا توجد بيانات');
  await page.locator('[data-table-states] [data-state="error"]').click();
  await expect(table.getByRole('button', { name: 'إعادة المحاولة' })).toBeVisible();
});

test('chart: switches timeframe and receives live ticks', async ({ page }) => {
  await openGallery(page);
  const chart = page.locator('price-chart');
  await expect(chart.locator('canvas').first()).toBeVisible();
  await chart.getByRole('button', { name: 'H4' }).click();
  await expect(chart.getByRole('button', { name: 'H4' })).toHaveAttribute('aria-pressed', 'true');
  await expect(chart.locator('.chart-status')).toBeHidden();
  await expect(chart.locator('.chart-last')).toHaveText(/^\d{4}\.\d{2}$/);
  await expect(page.locator('.topbar status-badge')).toHaveText('متصل');
});

test('no horizontal page scroll', async ({ page }) => {
  await openGallery(page);
  const overflow = await page.evaluate(
    // clientWidth is the layout viewport; innerWidth grows when a phone zooms out to fit wide content.
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
});

test('mobile drawer opens, traps nothing behind, closes with Esc', async ({ page, isMobile }) => {
  test.skip(!isMobile, 'drawer only exists on narrow screens');
  await openGallery(page);
  const nav = page.locator('#app-nav');
  await expect(nav).toBeHidden();
  const toggle = page.getByRole('button', { name: 'فتح القائمة' });
  await toggle.click();
  await expect(nav).toBeVisible();
  // Focus goes to the first page link (the brand link above it only leads home).
  await expect(nav.locator('.nav-link').first()).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(nav).toBeHidden();
  await expect(page.getByRole('button', { name: 'فتح القائمة' })).toBeFocused();
});

test('screenshots for visual review', async ({ page, isMobile }, info) => {
  const name = isMobile ? 'mobile' : 'desktop';
  await page.emulateMedia({ colorScheme: 'light' });
  await openGallery(page);
  await page.screenshot({ path: info.outputPath(`${name}-ar-light.png`), fullPage: !isMobile });
  await page.getByRole('button', { name: 'التبديل إلى الوضع الليلي' }).click();
  await page.getByRole('button', { name: 'Switch to English' }).click();
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
  await page.waitForTimeout(300);
  await page.screenshot({ path: info.outputPath(`${name}-en-dark.png`), fullPage: !isMobile });
});
