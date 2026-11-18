// P4-T18 acceptance (US-26 → US-29) against the mock API.
import { expect, test } from '@playwright/test';

const PAGE = '/backtest.html?mock=1';

async function open(page) {
  const errors = [];
  page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(PAGE);
  await expect(page.locator('#bt-strategy option')).toHaveCount(2);
  return errors;
}

async function runOnce(page) {
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-run-status]')).toHaveText('اكتمل', { timeout: 10_000 });
}

test('form is generated from the strategy schema', async ({ page }) => {
  const errors = await open(page);
  await page.locator('#bt-strategy').selectOption('trend_pullback');
  await expect(page.locator('#bt-param-rsi_low')).toHaveValue('40');
  await expect(page.getByLabel('RSI أدنى')).toBeVisible();
  await page.locator('#bt-strategy').selectOption('london_breakout');
  await expect(page.locator('#bt-param-window_start')).toHaveValue('7');
  await expect(page.locator('#bt-param-rsi_low')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('single run: queued → done, gate, metrics, equity, trades, history, deep link', async ({
  page,
}) => {
  const errors = await open(page);
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-run-status]')).toHaveText(/في الانتظار|قيد التشغيل/);
  await expect(page.locator('[data-run-status]')).toHaveText('اكتمل', { timeout: 10_000 });

  const result = page.locator('[data-result]');
  await expect(result.locator('.bt-gate')).toBeVisible();
  await expect(result.locator('.bt-gate li')).toHaveCount(3);
  await expect(result.locator('stat-tile')).toHaveCount(8);
  await expect(result.locator('equity-chart canvas').first()).toBeVisible();
  await expect(result.locator('data-table tbody tr').first()).toBeVisible();

  await expect(page.locator('[data-history] tbody tr')).toHaveCount(1);
  expect(new URL(page.url()).searchParams.get('run')).toMatch(/^mock-/);
  expect(errors).toEqual([]);
});

test('walk-forward: combination count and the 50-combination guard', async ({ page }) => {
  await open(page);
  await page.locator('#bt-strategy').selectOption('trend_pullback');
  await page.getByRole('button', { name: 'Walk-forward' }).click();
  await expect(page.locator('#bt-train')).toBeVisible();
  await page.locator('#bt-param-rsi_low').fill('35, 40, 45');
  await page.locator('#bt-param-rr1').fill('1.5, 2');
  await expect(page.locator('[data-combos]')).toHaveText('6 تركيبة (الحد الأقصى 50)');

  await page.locator('#bt-param-rsi_high').fill('50, 55, 60, 65, 70, 75, 80, 85, 90');
  await expect(page.locator('[data-combos]')).toHaveText(/54 تركيبة/);
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-form-error]')).toContainText('أكبر من 50');

  await page.locator('#bt-param-rsi_high').fill('55');
  await runOnce(page);
  await expect(page.locator('[data-result]')).toContainText('خارج العينة');
  await expect(page.locator('[data-result] data-table').first().locator('tbody tr')).toHaveCount(3);
});

test('client-side validation', async ({ page }) => {
  await open(page);
  await page.locator('#bt-risk').fill('3');
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-form-error]')).toHaveText('المخاطرة بين 0.1% و 2%');
  await page.locator('#bt-risk').fill('1');
  await page.locator('#bt-to').fill('2020-01-01');
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-form-error]')).toHaveText(
    'تاريخ النهاية يجب أن يكون بعد البداية',
  );
  await expect(page.locator('[data-history] tbody tr td')).toContainText('لا توجد بيانات');
});

test('compare two runs', async ({ page }) => {
  await open(page);
  await runOnce(page);
  await page.locator('#bt-strategy').selectOption('london_breakout');
  await runOnce(page);
  const boxes = page.locator('[data-history] tbody input[type="checkbox"]');
  await expect(boxes).toHaveCount(2);
  await expect(page.locator('[data-compare]')).toBeDisabled();
  await boxes.nth(0).check();
  await boxes.nth(1).check();
  await page.locator('[data-compare]').click();
  const card = page.locator('[data-compare-card]');
  await expect(card).toBeVisible();
  await expect(card.locator('thead th')).toHaveCount(3); // label column + 2 runs
  await expect(card.locator('.equity-legend span')).toHaveCount(2);
});

test('profit lock: strategy rule, pips or off, shown per run and compared', async ({ page }) => {
  await open(page);
  const lock = page.locator('#bt-lock');
  const hint = page.locator('[data-lock-hint]');
  await expect(lock).toHaveValue('strategy'); // the settings page's choice
  await page.locator('#bt-strategy').selectOption('trend_pullback');
  await expect(hint).toHaveText('هذه الاستراتيجية بلا قاعدة تأمين خاصة بها');
  await page.locator('#bt-strategy').selectOption('london_breakout');
  await expect(hint).toContainText(
    'عند ربح 1.25R ← الوقف على ربح 0.5R · عند ربح 2R ← الوقف على ربح 1R',
  );
  await expect(hint).toContainText('ثم كل 0.75R إضافية');
  await runOnce(page);
  await expect(page.locator('[data-result] [data-locked="true"]')).toContainText('0.5R');

  // Two pip levels with steps: 50 → entry, 100 → +50, then +50 per 50 more.
  await lock.selectOption('pips');
  await expect(page.locator('[data-lock-pips]')).toBeVisible();
  await expect(page.locator('#bt-lock2-trigger')).toBeDisabled();
  await page.locator('#bt-lock-trigger').fill('50');
  await page.locator('#bt-lock-amount').fill('0');
  await page.locator('input[name="lock2_on"]').check();
  await page.locator('#bt-lock2-trigger').fill('100');
  await page.locator('#bt-lock2-amount').fill('60');
  await page.locator('#bt-lock2-amount').fill('100'); // not below its trigger
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-form-error]')).toContainText('المستوى 2');
  await page.locator('#bt-lock2-amount').fill('50');
  await page.locator('input[name="lock_trail"]').check();
  await expect(hint).toHaveText(
    'عند ربح 50 pip ($5.00) ← الوقف عند سعر الدخول · عند ربح 100 pip ($10.00) ← الوقف على ربح 50 pip ($5.00) · ثم كل 50 pip ($5.00) إضافية يرتفع الوقف 50 pip ($5.00)',
  );
  await runOnce(page);
  await expect(page.locator('[data-result] [data-lock="pips"]')).toContainText('ثم كل 50 pip');

  await lock.selectOption('off');
  await expect(page.locator('[data-lock-pips]')).toBeHidden();
  await runOnce(page);
  await expect(page.locator('[data-result] [data-locked="false"]')).toContainText('متوقف');

  const boxes = page.locator('[data-history] tbody input[type="checkbox"]');
  await boxes.nth(0).check();
  await boxes.nth(1).check();
  await page.locator('[data-compare]').click();
  const row = page.locator('[data-compare-card] tbody tr', { hasText: 'تأمين الأرباح' });
  await expect(row.locator('td')).toHaveText([/متوقف/, /50 pip/]);
});

test('switching language re-renders results', async ({ page, isMobile }) => {
  await open(page);
  await runOnce(page);
  await page.getByRole('button', { name: 'Switch to English' }).click();
  await expect(page.locator('[data-run-status]')).toHaveText('Done');
  await expect(page.locator('[data-result] .bt-gate')).toContainText('Auto-trading eligibility');
  await expect(page.getByLabel('Target 1 (R)')).toBeVisible();
  if (!isMobile) await expect(page.locator('h1')).toHaveText('Backtest');
});

test('no horizontal overflow and screenshots', async ({ page, isMobile }, info) => {
  await page.emulateMedia({ colorScheme: 'light' });
  await open(page);
  await runOnce(page);
  await expect(page.locator('[data-result] data-table tbody tr').first()).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  const name = isMobile ? 'mobile' : 'desktop';
  await page.screenshot({ path: info.outputPath(`${name}-backtest.png`), fullPage: true });
});

test('form fields stay inside their card', async ({ page }) => {
  await open(page);
  for (const strategy of ['london_breakout', 'trend_pullback']) {
    await page.locator('#bt-strategy').selectOption(strategy);
    const card = await page.locator('.bt-form-card').boundingBox();
    const boxes = await page
      .locator('.bt-form-card :is(input, select)')
      .evaluateAll((els) =>
        els.filter((e) => e.offsetParent).map((e) => e.getBoundingClientRect().toJSON()),
      );
    for (const b of boxes) {
      expect(b.left).toBeGreaterThanOrEqual(card.x - 1);
      expect(b.right).toBeLessThanOrEqual(card.x + card.width + 1);
    }
  }
});

test('Arabic dates are not forced left-to-right; money uses $', async ({ page }) => {
  await open(page);
  await runOnce(page);
  const dateCell = page.locator('[data-history] tbody tr td').nth(1);
  expect(await dateCell.locator('.num').count()).toBe(0);
  const net = page.locator('[data-result] stat-tile').nth(4);
  await expect(net).toContainText('$');
  await expect(net).not.toContainText('US$');
});
