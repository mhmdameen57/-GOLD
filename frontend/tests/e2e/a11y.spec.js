// P4-T21: axe-core on every page (Arabic + English, light + dark) — no serious/critical issues.
import AxeBuilder from '@axe-core/playwright';
import { expect, test } from '@playwright/test';

const PAGES = [
  '/',
  '/signals.html',
  '/trades.html',
  '/performance.html',
  '/backtest.html',
  '/settings.html',
  '/guide.html',
  '/admin.html',
  '/register.html',
];

async function audit(page) {
  const results = await new AxeBuilder({ page })
    // The chart canvases are decorative-with-text-alternative (price + legend are real text).
    .exclude('.chart-canvas canvas')
    .exclude('.equity-canvas canvas')
    .analyze();
  return results.violations
    .filter((v) => ['serious', 'critical'].includes(v.impact))
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`);
}

for (const path of PAGES) {
  test(`axe: ${path} (ar, light)`, async ({ page }) => {
    await page.goto(`${path}${path.includes('?') ? '&' : '?'}mock=1`);
    await page.waitForLoadState('networkidle');
    await page.waitForTimeout(600);
    expect(await audit(page)).toEqual([]);
  });
}

test('axe: login page', async ({ page }) => {
  await page.goto('/?mock=1');
  await page.locator('[data-logout]').click();
  await expect(page).toHaveURL(/login/);
  expect(await audit(page)).toEqual([]);
});

test('axe: dashboard and signals drawer in English + dark', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('lang', 'en');
    localStorage.setItem('theme', 'dark');
  });
  await page.goto('/?mock=1');
  await page.waitForLoadState('networkidle');
  expect(await audit(page)).toEqual([]);
  await page.goto('/signals.html?id=sig-1001');
  await expect(page.locator('dialog.drawer')).toBeVisible();
  await page.waitForTimeout(400);
  expect(await audit(page)).toEqual([]);
});
