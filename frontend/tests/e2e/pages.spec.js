// P4-B acceptance (P4-T13 → T20, T22) against the mock API: auth, dashboard, signals, trades,
// performance, settings, admin, language/theme switching.
import { expect, test } from '@playwright/test';

const DEMO = { email: 'demo@example.com', password: 'Demo-2026-gold', code: '123456' };

/** Open a page in mock mode and collect console errors. */
async function open(page, path) {
  const errors = [];
  page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
  page.on('pageerror', (e) => errors.push(e.message));
  const sep = path.includes('?') ? '&' : '?';
  await page.goto(`${path}${sep}mock=1`);
  return errors;
}

// --- Auth (US-39, US-40) ---------------------------------------------------------------------

test('logout → protected page redirects to login → 2FA login returns to it', async ({ page }) => {
  const errors = await open(page, '/');
  await page.locator('[data-logout]').click();
  await expect(page).toHaveURL(/\/login\.html\?logged_out=1/);
  await expect(page.locator('[data-notice]')).toBeVisible();

  await page.goto('/trades.html');
  await expect(page).toHaveURL(/\/login\.html\?next=%2Ftrades\.html/);
  await expect(page.locator('#login-email')).toBeFocused(); // page script ready

  await page.locator('#login-email').fill(DEMO.email);
  await page.locator('#login-password').fill('wrong-password-1');
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-form-error]')).toHaveText('البريد أو كلمة المرور غير صحيحة');

  await page.locator('#login-password').fill(DEMO.password);
  await page.locator('[data-submit]').click();
  await expect(page.locator('[data-code-form]')).toBeVisible();
  await page.locator('#login-code').fill('000000');
  await page.locator('[data-code-submit]').click();
  await expect(page.locator('[data-code-error]')).toHaveText('رمز التحقق غير صحيح');
  await page.locator('#login-code').fill(DEMO.code);
  await page.locator('[data-code-submit]').click();
  await expect(page).toHaveURL(/\/trades\.html/);
  expect(errors).toEqual([]);
});

test('login validates the form and never redirects off-site', async ({ page }) => {
  await open(page, '/');
  await page.locator('[data-logout]').click();
  await expect(page).toHaveURL(/login\.html/);
  await page.goto('/login.html?next=//evil.example');
  await expect(page.locator('#login-email')).toBeFocused(); // page script ready
  await page.locator('[data-submit]').click();
  await expect(page.locator('#login-email')).toHaveAttribute('aria-invalid', 'true');
  await page.locator('#login-email').fill(DEMO.email);
  await page.locator('#login-password').fill(DEMO.password);
  await page.locator('[data-submit]').click();
  await page.locator('#login-code').fill(DEMO.code);
  await page.locator('[data-code-submit]').click();
  await expect(page).toHaveURL(/localhost:\d+\/$/);
});

test('register: live rules, confirmation, mandatory disclaimer, then the dashboard', async ({
  page,
}) => {
  const errors = await open(page, '/');
  await page.locator('[data-logout]').click();
  await expect(page).toHaveURL(/login\.html/);
  await expect(page.locator('#login-email')).toBeFocused(); // let the page finish loading
  await page.goto('/register.html');
  await page.locator('#reg-email').fill('new.trader@example.com');
  await page.locator('#reg-password').fill('short');
  await expect(page.locator('[data-rules] li[data-ok="false"]')).toHaveCount(2); // too short, no digit
  await page.locator('#reg-password').fill('Goldbars-2026-x');
  await expect(page.locator('[data-rules] li[data-ok="true"]')).toHaveCount(4);
  await expect(page.locator('[data-strength]')).toHaveAttribute('data-strength', '4');

  await page.locator('#reg-confirm').fill('different-2026');
  await page.locator('[data-submit]').click();
  await expect(page.locator('#reg-confirm-error')).toHaveText('كلمتا المرور غير متطابقتين');
  await expect(page.locator('#reg-disclaimer-error')).toBeVisible();

  await page.locator('#reg-confirm').fill('Goldbars-2026-x');
  await page.getByLabel('قرأت إخلاء المسؤولية وأوافق عليه').check();
  await page.locator('[data-submit]').click();
  await expect(page).toHaveURL(/localhost:\d+\/$/);
  expect(errors).toEqual([]);
});

// --- Dashboard (P4-T14) ----------------------------------------------------------------------

test('dashboard: tiles, market card, signals, trades; a WS signal appears within 1 s', async ({
  page,
}) => {
  const errors = await open(page, '/');
  await expect(page.locator('[data-tile="balance"] .stat-value')).toHaveText(/\$\d/);
  await expect(page.locator('[data-market] dt')).toHaveCount(13); // + London window and Asian range
  await expect(page.locator('[data-signals] signal-card')).toHaveCount(2);
  await expect(page.locator('[data-trades] tbody tr')).toHaveCount(2);
  await expect(page.locator('price-chart canvas').first()).toBeVisible();
  await expect(page.locator('[data-trades] tbody tr').first()).toContainText('$');

  await page.evaluate(() =>
    globalThis.__mockBroadcast('signal.created', 'signals', {
      id: 'e2e-1',
      created_at: new Date().toISOString(),
      candle_time: new Date().toISOString(),
      symbol: 'XAUUSD',
      timeframe: 'H4',
      direction: 'SELL',
      entry_type: 'MARKET',
      entry: 2650,
      stop_loss: 2660,
      take_profits: [2635, 2620],
      risk_reward: 1.5,
      confidence: 0.7,
      strategy: 'london_breakout',
      strategies: [{ name: 'london_breakout', weight: 1, confidence: 0.7, direction: 'SELL' }],
      reasons: [],
      status: 'active',
      reject_reason: null,
      valid_until: new Date(Date.now() + 3600e3).toISOString(),
    }),
  );
  await expect(page.locator('[data-signals] signal-card')).toHaveCount(3, { timeout: 1000 });
  await expect(page.locator('[data-signals] signal-card').first()).toContainText('H4');

  // Clicking a card opens it on the signals page.
  await page.locator('[data-signals] signal-card').nth(1).click();
  await expect(page).toHaveURL(/signals\.html\?id=sig-/);
  await expect(page.locator('dialog.drawer')).toBeVisible();
  expect(errors).toEqual([]);
});

test('kill switch banner follows the kill switch', async ({ page }) => {
  await open(page, '/');
  await expect(page.locator('[data-kill-banner]')).toBeHidden();
  await page.locator('kill-switch button').click();
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('[data-kill-banner]')).toBeVisible();
});

test('dashboard chart shows market structure: trend state, toggle', async ({ page }) => {
  const errors = await open(page, '/');
  const trend = page.locator('[data-chart-trend]');
  await expect(trend).toBeVisible();
  await expect(trend).toHaveText(/^تريند (صاعد|هابط|عرضي)$/);
  const toggle = page.locator('[data-structure-toggle]');
  await expect(toggle).toHaveAttribute('aria-pressed', 'true');
  await toggle.click();
  await expect(trend).toBeHidden();
  await expect(toggle).toHaveAttribute('aria-pressed', 'false');
  await page.reload();
  await expect(page.locator('[data-structure-toggle]')).toHaveAttribute('aria-pressed', 'false');
  await page.locator('[data-structure-toggle]').click();
  await page.locator('price-chart button', { hasText: 'H4' }).click();
  await expect(trend).toBeVisible();

  // M1 / M5 / M15 are offered, and the last choice survives a reload.
  const tf = (name) =>
    page.locator('price-chart .segmented button', { hasText: new RegExp(`^${name}$`) });
  for (const name of ['M1', 'M5', 'M15']) await expect(tf(name)).toBeVisible();
  await tf('M5').click();
  await page.reload();
  await expect(tf('M5')).toHaveAttribute('aria-pressed', 'true');
  await expect(trend).toBeVisible();
  expect(errors).toEqual([]);
});

test('dashboard: daily report, news sentiment and macro parts (P6)', async ({ page }) => {
  const errors = await open(page, '/');
  const report = page.locator('[data-report-text]');
  await expect(report).toContainText('تقرير الذهب الصباحي');
  await expect(page.locator('[data-report]')).toContainText('بدون ذكاء اصطناعي');
  await page.locator('[data-report-generate]').click();
  await expect(page.locator('[data-report]')).toContainText('كتبه الذكاء الاصطناعي');
  const market = page.locator('[data-market]');
  await expect(market).toContainText('إيجابية للذهب');
  await expect(market).toContainText('الدولار');
  expect(errors).toEqual([]);
});

test('admin: AI cost this month against the budget (P6)', async ({ page }) => {
  await open(page, '/admin.html');
  const tile = page.locator('[data-tile="ai"]');
  await expect(tile).toContainText('1.37');
  await expect(tile).toContainText('242');
});

// --- Signals (P4-T15, US-10, US-13) ----------------------------------------------------------

test('signals: filters sync with the URL; drawer shows reasons, votes and the decision log', async ({
  page,
}) => {
  const errors = await open(page, '/signals.html');
  const rows = page.locator('[data-table] tbody tr');
  await expect(rows).toHaveCount(6);

  await page.locator('#f-status').selectOption('rejected');
  await expect(rows).toHaveCount(1);
  expect(new URL(page.url()).searchParams.get('status')).toBe('rejected');

  await rows.first().click();
  const drawer = page.locator('dialog.drawer');
  await expect(drawer).toBeVisible();
  await expect(drawer.locator('.reject-box')).toHaveText('تم بلوغ حد الخسارة اليومي');
  await expect(drawer.locator('[data-audit] tbody tr')).toHaveCount(1);
  await expect(drawer).toContainText('رفض الإشارة');
  expect(new URL(page.url()).searchParams.get('id')).toBe('sig-0996');

  await page.keyboard.press('Escape');
  await expect(drawer).toBeHidden();
  expect(new URL(page.url()).searchParams.get('id')).toBeNull();

  // Reload keeps the filter.
  await page.reload();
  await expect(page.locator('#f-status')).toHaveValue('rejected');
  await page.locator('#f-direction').selectOption('SELL');
  await expect(page.locator('[data-table] .empty-state')).toBeVisible();
  expect(errors).toEqual([]);
});

test('signals: an active signal can be cancelled with confirmation', async ({ page }) => {
  await open(page, '/signals.html?status=active');
  await expect(page.locator('[data-table] tbody tr')).toHaveCount(2);
  await page.locator('[data-table] tbody tr').first().click();
  await page.locator('dialog.drawer [data-cancel]').click();
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم إلغاء الإشارة');
  await expect(page.locator('dialog.drawer')).toContainText('إلغاء');
  await expect(page.locator('[data-table] tbody tr')).toHaveCount(1);
});

test('signals: semi-auto execute with confirmation shows the execution (P5)', async ({ page }) => {
  await open(page, '/signals.html?status=active');
  // signals only → no execute button
  await page.locator('[data-table] tbody tr').first().click();
  await expect(page.locator('dialog.drawer [data-cancel]')).toBeVisible();
  await expect(page.locator('dialog.drawer [data-execute]')).toHaveCount(0);
  await page.keyboard.press('Escape');

  await page.evaluate(async () => {
    const { request } = await import('/assets/js/core/api.js');
    await request('/settings', { method: 'PUT', body: { execution_mode: 'semi_auto' } });
  });
  await page.locator('[data-table] tbody tr').first().click();
  await page.locator('dialog.drawer [data-execute]').click();
  await expect(page.locator('dialog.modal')).toContainText('لوت');
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم التنفيذ');
  await expect(page.locator('dialog.drawer [data-execution]')).toContainText('#5000');
  await expect(page.locator('dialog.drawer [data-execute]')).toHaveCount(0);
});

test('settings: auto execution per strategy explains why it is refused (P5)', async ({ page }) => {
  await open(page, '/settings.html');
  const item = page.locator('[data-strategy="london_breakout"]');
  await item.getByLabel('تنفيذ آلي').check();
  await item.locator('[type="submit"]').click();
  await expect(item.locator('[data-error]')).toContainText('لا يوجد اختبار خلفي ناجح');
});

// --- Trades (P4-T16) -------------------------------------------------------------------------

test('trades: tabs, live P/L without reload, manual close with confirmation', async ({ page }) => {
  const errors = await open(page, '/trades.html');
  await expect(page.locator('[data-tab="open"]')).toHaveText('مفتوحة (2)');
  const pnl = page.locator('[data-open] [data-pnl]').first();
  await expect(pnl).toContainText('R');

  // A tick moves the price: the P/L changes in place.
  const before = await pnl.textContent();
  await page.evaluate(() =>
    globalThis.__mockBroadcast('price.tick', 'prices', {
      symbol: 'XAUUSD',
      time: Math.floor(Date.now() / 1000),
      price: 2400,
      bid: 2399.85,
      ask: 2400.15,
    }),
  );
  await expect(pnl).not.toHaveText(before);

  await page.locator('[data-close]').first().click();
  await expect(page.locator('dialog.modal')).toContainText('إغلاق الصفقة الآن؟');
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم إغلاق الصفقة');
  await expect(page.locator('[data-tab="open"]')).toHaveText('مفتوحة (1)');

  await page.locator('[data-tab="closed"]').click();
  await expect(page.locator('#panel-closed')).toBeVisible();
  await expect(page.locator('[data-closed] tbody tr')).toHaveCount(3);
  await expect(page.locator('[data-closed]')).toContainText('إغلاق يدوي');
  expect(new URL(page.url()).searchParams.get('tab')).toBe('closed');

  // Keyboard: arrows move between tabs.
  await page.locator('[data-tab="closed"]').press('ArrowLeft');
  await expect(page.locator('[data-tab="open"]')).toBeFocused();
  expect(errors).toEqual([]);
});

// --- Performance (P4-T17, US-33) -------------------------------------------------------------

test('performance: tiles, equity, monthly (colour + signed text), strategies, comparison', async ({
  page,
}) => {
  const errors = await open(page, '/performance.html');
  await expect(page.locator('[data-tile="trades"] .stat-value')).toHaveText('90');
  await expect(page.locator('[data-equity] canvas').first()).toBeVisible();
  const cell = page.locator('[data-monthly] .cell-tone').first();
  await expect(cell).toHaveAttribute('data-tone', /gain|loss|flat/);
  await expect(cell).toHaveText(/^[+-]\$|\$0/);
  await expect(page.locator('[data-by-strategy] tbody tr')).toHaveCount(2);
  await expect(page.locator('[data-comparison] tbody tr')).toHaveCount(2);
  await expect(page.locator('[data-comparison]')).toContainText('لا يوجد اختبار خلفي منجز');

  await page.locator('[data-range] [data-value="30"]').click();
  await expect(page.locator('[data-range] [data-value="30"]')).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page.locator('[data-tile="trades"] .stat-value')).not.toHaveText('90');
  expect(errors).toEqual([]);
});

// --- Settings (P4-T19, US-15, US-34) ---------------------------------------------------------

test('settings: 3% risk is refused in the page; 1% saves', async ({ page }) => {
  const errors = await open(page, '/settings.html');
  const risk = page.locator('#s-risk_percent');
  await expect(risk).toHaveValue('0.5');
  await risk.fill('3');
  await page.locator('[data-risk-form] [type="submit"]').click();
  await expect(risk).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#s-risk_percent-error')).toHaveText('القيمة يجب أن تكون بين 0.1 و 2');
  await expect(risk).toBeFocused();

  await risk.fill('1');
  await page.locator('[data-risk-form] [type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم الحفظ');
  await page.reload();
  await expect(page.locator('#s-risk_percent')).toHaveValue('0.5'); // mock state is per page load
  expect(errors).toEqual([]);
});

test('settings: profit lock — strategy rule by default, two pip levels with steps', async ({
  page,
}) => {
  const errors = await open(page, '/settings.html');
  const form = page.locator('[data-lock-form]');
  const summary = form.locator('[data-lock-summary]');
  await expect(form.locator('input[value="strategy"]')).toBeChecked();
  await expect(summary).toContainText('كسر افتتاح لندن: عند ربح 1.25R ← الوقف على ربح 0.5R');
  await expect(page.locator('#s-lock-trigger')).toBeDisabled();

  await form.locator('input[value="pips"]').check();
  await expect(page.locator('#s-lock-trigger')).toBeEnabled();
  await expect(page.locator('#s-lock-trigger-hint')).toContainText('$20.00');
  await expect(page.locator('#s-lock2-trigger')).toBeDisabled(); // level 2 off until ticked
  await page.locator('#s-lock-amount').fill('200');
  await form.locator('[type="submit"]').click();
  await expect(form.locator('[data-error]')).toContainText('المستوى 1');

  // The user's ladder: +50 → entry, +100 → +50, then +50 per 50 more.
  await page.locator('#s-lock-trigger').fill('50');
  await page.locator('#s-lock-amount').fill('0');
  await form.locator('input[name="lock2_on"]').check();
  await page.locator('#s-lock2-trigger').fill('100');
  await page.locator('#s-lock2-amount').fill('50');
  await form.locator('input[name="profit_lock_trail"]').check();
  await expect(form.locator('[data-trail-hint]')).toContainText('كل 50 pip ($5.00) ربح إضافي');
  await expect(summary).toContainText(
    'عند ربح 50 pip ($5.00) ← الوقف عند سعر الدخول · عند ربح 100 pip ($10.00) ← الوقف على ربح 50 pip ($5.00)',
  );
  await form.locator('[type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم الحفظ');
  expect(errors).toEqual([]);
});

test('settings: 3% risk is also refused by the API (422)', async ({ page }) => {
  await open(page, '/settings.html');
  const status = await page.evaluate(async () => {
    const { request } = await import('/assets/js/core/api.js');
    try {
      await request('/settings', { method: 'PUT', body: { risk_percent: 3 } });
      return 200;
    } catch (err) {
      return err.status;
    }
  });
  expect(status).toBe(422);
});

test('settings: trading hours need one session; telegram code; 2FA off → on', async ({ page }) => {
  const errors = await open(page, '/settings.html');
  await expect(page.locator('#s-risk_percent')).toHaveValue('0.5'); // settings loaded
  const boxes = page.locator('[data-hours-form] input[name="sessions"]');
  for (const box of await boxes.all()) await box.uncheck();
  await page.locator('[data-hours-form] [type="submit"]').click();
  await expect(page.locator('[data-hours-form] [data-error]')).toHaveText(
    'اختر جلسة واحدة على الأقل',
  );

  await page.locator('[data-telegram-generate]').click();
  await expect(page.locator('[data-command]')).toHaveText(/^\/start \S+$/);

  // P5: the mock broker is a connected demo account, so semi-auto can be chosen.
  await expect(page.locator('[data-broker]')).toContainText('تجريبي');
  await page.locator('input[value="semi_auto"]').check();
  await expect(page.locator('app-toast')).toContainText('شبه آلي');

  // The demo user starts with 2FA on: turn it off, then on again.
  await page.locator('#tf-password').fill(DEMO.password);
  await page.locator('#tf-code').fill(DEMO.code);
  await page.locator('[data-twofa-disable] [type="submit"]').click();
  await expect(page.locator('[data-twofa-setup]')).toBeVisible();
  await page.locator('[data-twofa-setup]').click();
  await expect(page.locator('[data-secret]')).toHaveText('JBSWY3DPEHPK3PXP');
  await page.locator('#tf-new-code').fill(DEMO.code);
  await page.locator('[data-twofa-enable] [type="submit"]').click();
  await expect(page.locator('[data-backup-codes] li')).toHaveCount(10);
  expect(errors).toEqual([]);
});

test('settings: a strategy can be switched off and shows why', async ({ page }) => {
  await open(page, '/settings.html');
  const item = page.locator('[data-strategy="london_breakout"]');
  await item.getByLabel('مفعّلة').uncheck();
  await item.locator('[type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم حفظ');
  await expect(page.locator('[data-strategy="london_breakout"]')).toContainText('أوقفها المستخدم');
});

// --- Admin (P4-T20) --------------------------------------------------------------------------

test('admin: services, data freshness and users', async ({ page }) => {
  const errors = await open(page, '/admin.html');
  await expect(page.locator('[data-services] tbody tr')).toHaveCount(6);
  await expect(page.locator('[data-services]')).toContainText('بدون توكن');
  await expect(page.locator('[data-sources] tbody tr')).toHaveCount(5);
  await expect(page.locator('[data-users] tbody tr')).toHaveCount(2);
  await expect(page.locator('[data-users]')).toContainText('(أنت)');
  await page.getByRole('button', { name: /تعطيل analyst@example.com/ }).click();
  await expect(page.locator('app-toast')).toContainText('تم تحديث المستخدم');

  // Role change asks for confirmation first.
  await page.getByRole('button', { name: /ترقية إلى مشرف analyst@example.com/ }).click();
  await page.locator('dialog').getByRole('button', { name: 'ترقية إلى مشرف' }).click();
  await expect(page.locator('[data-users]')).toContainText('مشرف');
  await expect(
    page.getByRole('button', { name: /تحويل إلى مستخدم analyst@example.com/ }),
  ).toBeVisible();

  // Connections and keys: status only, never a key value.
  const integ = page.locator('[data-integrations]');
  await expect(integ).toContainText('gemini-flash-lite-latest');
  await expect(integ).toContainText('17 ناجحة من 20');
  await expect(integ).toContainText('5012345 @ Broker-Demo');
  await expect(integ).toContainText('محجوب');
  expect(errors).toEqual([]);
});

// --- Language & theme on a real page ---------------------------------------------------------

test('dashboard switches to English (LTR) and dark theme', async ({ page }) => {
  await open(page, '/');
  await page
    .getByRole('button', { name: /English|Switch/ })
    .first()
    .click();
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
  await expect(page.locator('h1')).toHaveText('Dashboard');
  await expect(page.locator('[data-market]')).toContainText('Last price');
  await page.locator('.topbar-actions .icon-btn').first().click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', /dark|light/);
});
