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

/** Open a settings section once the page script is ready (it marks the first tab selected). */
async function settingsTab(page, name) {
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toHaveCount(1);
  await page.locator(`#tab-${name}`).click();
  await expect(page.locator(`#panel-${name}`)).toBeVisible();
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
  await expect(page).toHaveURL(/:\d+\/$/); // the dashboard, on this origin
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
  await expect(page).toHaveURL(/:\d+\/$/); // the dashboard, on this origin
  expect(errors).toEqual([]);
});

// --- Dashboard (P4-T14) ----------------------------------------------------------------------

test('dashboard desk: pulse, next action, risk room, sessions, dock; a WS signal within 1 s', async ({
  page,
}) => {
  const errors = await open(page, '/');
  const pulse = page.locator('[data-market]');
  await expect(pulse.locator('dt')).toHaveCount(7);
  await expect(pulse.locator('[data-cell="event"]')).toContainText('US CPI');
  await expect(pulse.locator('[data-event-countdown]')).toContainText(/\d/);

  // Next action: the active signal with the highest confidence (sig-1001, BUY H1, 72%).
  const next = page.locator('[data-next]');
  await expect(next.locator('[data-next-signal]')).toHaveAttribute('data-next-signal', 'sig-1001');
  await expect(next).toContainText(/72\W?%/); // Intl adds a direction mark in Arabic
  await expect(next.getByRole('link', { name: 'افتح الإشارة للتنفيذ' })).toHaveAttribute(
    'href',
    '/signals.html?id=sig-1001',
  );

  // Risk room (admin): daily / weekly loss and open positions as meters with their numbers.
  const risk = page.locator('[data-risk]');
  await expect(risk.locator('[data-meter="daily"]')).toContainText(/\$\d/);
  await expect(risk.locator('[data-meter="positions"]')).toContainText('2 / 2');
  await expect(risk.locator('[data-meter="positions"]')).toHaveAttribute('data-level', 'danger');
  await expect(risk.getByRole('meter')).toHaveCount(3);
  await expect(page.locator('[data-prop]')).toBeHidden();

  // Sessions: three fixed sessions (one marked as now) and the London breakout window.
  await expect(page.locator('.sess-row[data-session]')).toHaveCount(4);
  await expect(page.locator('.sess-row[data-current]')).toHaveCount(1);
  await expect(page.locator('price-chart canvas').first()).toBeVisible();

  // Dock tabs: arrow keys move between them (RTL: ArrowLeft = next).
  const tabTrades = page.getByRole('tab', { name: /الصفقات المفتوحة/ });
  await tabTrades.click();
  await expect(page.locator('[data-trades] tbody tr')).toHaveCount(2);
  await expect(page.locator('[data-trades] tbody tr').first()).toContainText('$');
  await page.keyboard.press('ArrowLeft');
  const tabSignals = page.getByRole('tab', { name: /الإشارات النشطة/ });
  await expect(tabSignals).toBeFocused();
  await expect(tabSignals).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('#panel-trades')).toBeHidden();
  await expect(page.locator('[data-signals] tbody tr')).toHaveCount(2);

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
      confidence: 0.9,
      strategy: 'london_breakout',
      strategies: [{ name: 'london_breakout', weight: 1, confidence: 0.9, direction: 'SELL' }],
      reasons: [],
      status: 'active',
      reject_reason: null,
      valid_until: new Date(Date.now() + 3600e3).toISOString(),
    }),
  );
  await expect(page.locator('[data-signals] tbody tr')).toHaveCount(3, { timeout: 1000 });
  await expect(tabSignals).toHaveText('الإشارات النشطة (3)');
  // The new signal is more confident: it becomes the next action.
  await expect(next.locator('[data-next-signal]')).toHaveAttribute('data-next-signal', 'e2e-1');
  await expect(next).toContainText('H4');

  // A row opens the signal on the signals page.
  await page.locator('[data-signals] tbody tr').nth(1).click();
  await expect(page).toHaveURL(/signals\.html\?id=sig-/);
  // The signals page shows it beside its list (in a drawer at ≤1024px).
  await expect(page.locator('[data-signal-detail]')).toBeVisible();
  expect(errors).toEqual([]);
});

test('dashboard: funded account limits as meters (prop)', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('mock_prop', '1'));
  const errors = await open(page, '/');
  const prop = page.locator('[data-prop]');
  await expect(prop).toBeVisible();
  await expect(prop.locator('[data-meter="prop-daily"]')).toContainText('$180.00 / $400.00');
  await expect(prop.locator('[data-meter="prop-total"]')).toBeVisible();
  await expect(prop.locator('[data-meter="prop-profit"]')).toContainText('$800.00');
  await expect(prop.locator('[data-meter="prop-days"]')).toContainText('3 / 5');
  await expect(page.locator('[data-mode-banner]')).toContainText('5039874');
  expect(errors).toEqual([]);
});

test('dashboard: a non-admin sees no risk room and no trades tab', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('mock_role', 'user'));
  const errors = await open(page, '/');
  await expect(page.locator('[data-next-signal]')).toBeVisible();
  await expect(page.locator('[data-risk]')).toBeHidden();
  await expect(page.getByRole('tab')).toHaveCount(2);
  await expect(page.getByRole('tab', { name: /الإشارات النشطة/ })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await page.getByRole('tab', { name: 'التقرير اليومي' }).click();
  await expect(page.locator('[data-report-text]')).toBeVisible();
  await expect(page.locator('[data-report-generate]')).toBeHidden();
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
  await page.getByRole('tab', { name: 'التقرير اليومي' }).click();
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

/** The signals page shows details beside the list on wide screens, in a drawer at ≤1024px. */
const usesDrawer = (page) => page.viewportSize().width <= 1024;

test('signals: status chips and filters sync with the URL; details show reasons, votes and the decision log', async ({
  page,
}) => {
  const errors = await open(page, '/signals.html');
  const rows = page.locator('[data-list] .signal-row');
  await expect(rows).toHaveCount(6);

  const rejected = page.locator('[data-status-chips] [data-status="rejected"]');
  await rejected.click();
  await expect(rejected).toHaveAttribute('aria-pressed', 'true');
  await expect(rows).toHaveCount(1);
  expect(new URL(page.url()).searchParams.get('status')).toBe('rejected');

  await rows.first().click();
  const detail = page.locator('[data-signal-detail="sig-0996"]');
  await expect(detail).toBeVisible();
  await expect(detail.locator('.reject-box')).toHaveText('تم بلوغ حد الخسارة اليومي');
  await expect(detail.locator('[data-audit] tbody tr')).toHaveCount(1);
  await expect(detail).toContainText('رفض الإشارة');
  // Levels ladder: one target, the entry and the stop (no live price for a rejected signal).
  await expect(detail.locator('.ladder .rung')).toHaveCount(3);
  await expect(rows.first()).toHaveAttribute('aria-current', 'true');
  expect(new URL(page.url()).hash).toBe('#sig-0996');

  if (usesDrawer(page)) {
    // Closing the drawer clears the selection.
    await expect(page.locator('dialog.drawer')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.locator('dialog.drawer')).toBeHidden();
    expect(new URL(page.url()).hash).toBe('');
  } else {
    await expect(page.locator('dialog.drawer')).toHaveCount(0);
  }

  // Reload keeps the filter (and the selection, when there is one).
  await page.reload();
  await expect(rejected).toHaveAttribute('aria-pressed', 'true');
  if (!usesDrawer(page)) await expect(detail).toBeVisible();
  await page.locator('#f-direction').selectOption('SELL');
  await expect(page.locator('[data-list-state] [data-empty]')).toBeVisible();
  expect(errors).toEqual([]);
});

test('signals: the list is one tab stop with arrow keys; a live signal joins the top without taking the selection', async ({
  page,
}) => {
  const errors = await open(page, '/signals.html');
  const rows = page.locator('[data-list] .signal-row');
  await expect(rows).toHaveCount(6);
  await expect(page.locator('[data-signal-detail]')).toHaveCount(0);

  await rows.first().focus();
  await page.keyboard.press('ArrowDown');
  await expect(rows.nth(1)).toBeFocused();
  await page.keyboard.press('End');
  await expect(rows.nth(5)).toBeFocused();
  await page.keyboard.press('Home');
  await page.keyboard.press('ArrowDown');
  await expect(rows.nth(1)).toHaveAttribute('tabindex', '0');
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-signal-detail="sig-1000"]')).toBeVisible();
  expect(new URL(page.url()).hash).toBe('#sig-1000');

  await page.evaluate(() =>
    globalThis.__mockBroadcast('signal.created', 'signals', {
      id: 'sig-live',
      created_at: new Date().toISOString(),
      candle_time: new Date().toISOString(),
      symbol: 'XAUUSD',
      timeframe: 'H4',
      direction: 'SELL',
      entry_type: 'MARKET',
      entry: 2400,
      stop_loss: 2410,
      take_profits: [2385],
      risk_reward: 1.5,
      confidence: 0.7,
      strategy: 'sr_bounce',
      strategies: [],
      reasons: [],
      status: 'active',
      valid_until: new Date(Date.now() + 3600000).toISOString(),
      outcome: 'pending',
      result_r: null,
    }),
  );
  await expect(rows).toHaveCount(7);
  await expect(rows.first()).toHaveAttribute('data-id', 'sig-live');
  await expect(rows.first()).toHaveAttribute('data-new', '');
  await expect(page.locator('[data-list] [aria-current="true"]')).toHaveAttribute(
    'data-id',
    'sig-1000',
  );
  expect(new URL(page.url()).hash).toBe('#sig-1000');
  await expect(page.locator('[data-signal-detail="sig-1000"]')).toBeVisible();
  expect(errors).toEqual([]);
});

test('signals: an active signal can be cancelled with confirmation', async ({ page }) => {
  await open(page, '/signals.html?status=active');
  const rows = page.locator('[data-list] .signal-row');
  await expect(rows).toHaveCount(2);
  await rows.first().click();
  const detail = page.locator('[data-signal-detail]');
  await detail.locator('[data-cancel]').click();
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم إلغاء الإشارة');
  await expect(detail.locator('status-badge').first()).toContainText('ملغاة');
  await expect(detail.locator('[data-cancel]')).toHaveCount(0);
  await expect(rows).toHaveCount(1);
});

test('signals: semi-auto execute with confirmation shows the execution (P5)', async ({ page }) => {
  await open(page, '/signals.html?status=active');
  const rows = page.locator('[data-list] .signal-row');
  const detail = page.locator('[data-signal-detail]');
  // signals only → no execute button
  await rows.first().click();
  await expect(detail.locator('[data-cancel]')).toBeVisible();
  await expect(detail.locator('[data-execute]')).toHaveCount(0);
  // Leave the signal (close the drawer, or pick another row), switch the mode, come back.
  if (usesDrawer(page)) await page.keyboard.press('Escape');
  else await rows.nth(1).click();
  await page.evaluate(async () => {
    const { request } = await import('/assets/js/core/api.js');
    await request('/settings', { method: 'PUT', body: { execution_mode: 'semi_auto' } });
  });
  await rows.first().click();
  const chosen = page.locator('[data-signal-detail="sig-1001"]');
  await chosen.locator('[data-execute]').click();
  await expect(page.locator('dialog.modal')).toContainText('لوت');
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم التنفيذ');
  await expect(chosen.locator('[data-execution]')).toContainText('#5000');
  await expect(chosen.locator('[data-execute]')).toHaveCount(0);
});

test('settings: each strategy shows its auto-execution checklist before the toggle (P5)', async ({
  page,
}) => {
  const errors = await open(page, '/settings.html');
  await settingsTab(page, 'strategies');
  const item = page.locator('[data-strategy="london_breakout"]');
  const checklist = item.locator('[data-eligibility]');
  await expect(checklist).toContainText('غير مؤهلة بعد');
  await expect(checklist.locator('[data-key="proven"][data-ok="false"]')).toContainText(
    'لا يوجد اختبار خلفي ناجح',
  );
  await expect(checklist).toContainText('عامل الربح 1.18 (المطلوب أكثر من 1.3)');
  await expect(checklist.locator('[data-key="enabled"][data-ok="true"]')).toBeVisible();
  // Not eligible: the toggle is locked and says why, instead of failing with a 409 on save.
  await expect(item.getByLabel('تنفيذ آلي')).toBeDisabled();
  await expect(item).toContainText('يتاح عند تحقق كل الشروط أعلاه');
  // The list beside it switches the strategy shown.
  await page.locator('[data-strategy-pick="trend_pullback"]').click();
  await expect(page.locator('[data-strategy="trend_pullback"]')).toBeVisible();
  await expect(item).toBeHidden();
  expect(errors).toEqual([]);
});

test('settings: one section at a time — tabs with arrow keys, the hash, unsaved-changes bar', async ({
  page,
}) => {
  const errors = await open(page, '/settings.html');
  await expect(page.locator('#s-risk_percent')).toHaveValue('0.5');
  await expect(page.locator('#panel-risk')).toBeVisible();
  await expect(page.locator('#panel-engine')).toBeHidden();
  await expect(page).toHaveURL(/#risk$/);

  // The save bar appears only once the section changes; discard puts the value back.
  const bar = page.locator('[data-risk-form] [data-save-bar]');
  await expect(bar).toBeHidden();
  await page.locator('#s-max_open_trades').fill('3');
  await expect(bar).toBeVisible();
  await expect(page.locator('#tab-risk [data-dirty-dot]')).toBeVisible();
  await bar.locator('[data-discard]').click();
  await expect(page.locator('#s-max_open_trades')).toHaveValue('2');
  await expect(bar).toBeHidden();

  await page.locator('#tab-risk').focus();
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#tab-profit-lock')).toBeFocused();
  await expect(page.locator('#tab-profit-lock')).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('#panel-profit-lock')).toBeVisible();
  await expect(page).toHaveURL(/#profit-lock$/);
  await page.keyboard.press('End');
  await expect(page.locator('#tab-prefs')).toBeFocused();

  // A link to a section opens it (older #hours links land on trading & risk).
  await page.goto('/settings.html#hours');
  await expect(page.locator('#panel-risk')).toBeVisible();
  expect(errors).toEqual([]);
});

test('settings: engine section reads and saves the engine-only fields', async ({ page }) => {
  const errors = await open(page, '/settings.html');
  await settingsTab(page, 'engine');
  const form = page.locator('[data-engine-form]');
  await expect(form.locator('#e-news_countries')).toHaveValue('USD');
  await expect(form.locator('#e-health_window')).toHaveValue('40');
  await form.locator('#e-news_countries').fill('usd, eur');
  await form.locator('#e-health_window').fill('5');
  await form.locator('[type="submit"]').click();
  await expect(form.locator('#e-health_window')).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#e-health_window-error')).toHaveText(
    'القيمة يجب أن تكون بين 10 و 500',
  );

  await form.locator('#e-health_window').fill('60');
  await form.locator('[type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم الحفظ');
  await expect(form.locator('#e-news_countries')).toHaveValue('USD,EUR');
  await expect(page.locator('[data-meta="engine"]')).toContainText('USD,EUR');
  // The full PUT kept the risk settings as they were.
  const risk = await page.evaluate(async () => {
    const { request } = await import('/assets/js/core/api.js');
    return (await request('/engine/settings')).risk_percent;
  });
  expect(risk).toBe(0.5);
  expect(errors).toEqual([]);
});

// --- Trades (P4-T16) -------------------------------------------------------------------------

test('trades: summary, tabs, live P/L without reload, manual close with confirmation', async ({
  page,
}) => {
  const errors = await open(page, '/trades.html');
  await expect(page.locator('[data-tab="open"]')).toHaveText('مفتوحة (2)');
  await expect(page.locator('[data-stat="open"] .stat-value')).toHaveText('2');
  await expect(page.locator('[data-stat="exposure"] .stat-value')).toContainText('0.14');
  const pnl = page.locator('[data-open] [data-pnl]').first();
  await expect(pnl).toContainText('R');

  // A tick moves the price: the P/L and the floating total change in place.
  const floating = page.locator('[data-stat="floating"] .stat-value');
  await expect(floating).toContainText('$');
  const before = await pnl.textContent();
  const floatingBefore = await floating.textContent();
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
  await expect(floating).not.toHaveText(floatingBefore);

  await page.locator('[data-close]').first().click();
  await expect(page.locator('dialog.modal')).toContainText('إغلاق الصفقة الآن؟');
  await page.locator('dialog.modal button[value="confirm"]').click();
  await expect(page.locator('app-toast')).toContainText('تم إغلاق الصفقة');
  await expect(page.locator('[data-tab="open"]')).toHaveText('مفتوحة (1)');
  await expect(page.locator('[data-stat="open"] .stat-value')).toHaveText('1');

  await page.locator('[data-tab="closed"]').click();
  await expect(page.locator('#panel-closed')).toBeVisible();
  await expect(page.locator('[data-closed] tbody tr')).toHaveCount(3);
  await expect(page.locator('[data-closed]')).toContainText('إغلاق يدوي');
  expect(new URL(page.url()).searchParams.get('tab')).toBe('closed');

  // Keyboard: the arrows follow the reading direction (RTL: right = previous, left = next).
  await page.locator('[data-tab="closed"]').press('ArrowRight');
  await expect(page.locator('[data-tab="open"]')).toBeFocused();
  await expect(page.locator('#panel-open')).toBeVisible();
  await page.locator('[data-tab="open"]').press('ArrowRight');
  await expect(page.locator('[data-tab="log"]')).toBeFocused();
  await page.locator('[data-tab="log"]').press('ArrowLeft');
  await expect(page.locator('[data-tab="open"]')).toBeFocused();
  await page.locator('[data-tab="open"]').press('End');
  await expect(page.locator('[data-tab="log"]')).toHaveAttribute('aria-selected', 'true');
  expect(errors).toEqual([]);
});

test('trades: the execution log lists broker orders and shows why the failed ones failed', async ({
  page,
}) => {
  const errors = await open(page, '/trades.html?tab=log');
  await expect(page.locator('#panel-log')).toBeVisible();
  await expect(page.locator('[data-tab="log"]')).toHaveText('سجل التنفيذ (5)');
  const rows = page.locator('[data-log] tbody tr');
  await expect(rows).toHaveCount(5);
  const failed = rows.filter({ has: page.locator('[data-failed]') });
  await expect(failed).toHaveCount(2);
  await expect(failed.first()).toContainText('فشلت');
  await expect(failed.first()).toContainText('TRADE_RETCODE_PRICE_CHANGED');
  await expect(rows.first()).toContainText('#4821');
  await expect(page.locator('[data-log]')).toContainText('-$99.00');
  await expect(page.locator('[data-log-range]')).toContainText('5');
  expect(errors).toEqual([]);
});

// --- Performance (P4-T17, US-33) -------------------------------------------------------------

test('performance: KPIs, equity + underwater, monthly heatmap, strategies live vs backtest', async ({
  page,
}) => {
  const errors = await open(page, '/performance.html');
  await expect(page.locator('[data-tile="trades"] .stat-value')).toHaveText('90');
  await expect(page.locator('[data-tile="avg_r"] .stat-value')).toHaveText(/R$/);
  await expect(page.locator('[data-equity] canvas').first()).toBeVisible();
  await expect(page.locator('[data-underwater] svg[role="img"]')).toHaveAttribute(
    'aria-label',
    /أعمق تراجع/,
  );

  // Heatmap: a row per year, 12 months + the year; tinted cells always carry signed text.
  const heat = page.locator('[data-monthly] table');
  await expect(heat.locator('thead th')).toHaveCount(14);
  await expect(heat.locator('tbody tr')).toHaveCount(2);
  const cell = heat.locator('.hm-cell[data-tone="gain"], .hm-cell[data-tone="loss"]').first();
  await expect(cell.locator('.hm-ret')).toHaveText(/[+-]\d/); // sign + digits (bidi marks around)
  await expect(cell.locator('.hm-net')).toHaveText(/[+-]\$/);

  // Strategies: a live row and a backtest row each.
  const strategies = page.locator('[data-by-strategy] tbody');
  await expect(strategies).toHaveCount(2);
  await expect(page.locator('[data-by-strategy] tr[data-source="live"]')).toHaveCount(2);
  await expect(page.locator('[data-by-strategy] tr[data-source="backtest"] a')).toHaveAttribute(
    'href',
    '/backtest.html?run=bt-mock',
  );
  await expect(page.locator('[data-by-strategy]')).toContainText('لا يوجد اختبار خلفي منجز');

  await page.locator('[data-range] [data-value="30"]').click();
  await expect(page.locator('[data-range] [data-value="30"]')).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page.locator('[data-tile="trades"] .stat-value')).not.toHaveText('90');

  // Custom range: from / to dates.
  await page.locator('[data-range] [data-value="custom"]').click();
  await expect(page.locator('#perf-from')).toBeFocused();
  await page.locator('#perf-from').fill('2026-01-01');
  await page.locator('#perf-to').fill('2026-03-31');
  await page.locator('[data-custom] [type="submit"]').click();
  await expect(page).toHaveURL(/range=custom&from=2026-01-01&to=2026-03-31/);
  await expect(heat.locator('tbody tr')).toHaveCount(1);
  expect(errors).toEqual([]);
});

test('performance: no horizontal overflow on a phone', async ({ page }) => {
  await open(page, '/performance.html');
  await expect(page.locator('[data-monthly] table')).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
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
  await settingsTab(page, 'profit-lock');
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
  // Trading hours are part of the trading & risk section (one save for both).
  const boxes = page.locator('[data-risk-form] input[name="sessions"]');
  for (const box of await boxes.all()) await box.uncheck();
  await page.locator('[data-risk-form] [type="submit"]').click();
  await expect(page.locator('[data-risk-form] [data-error]')).toHaveText(
    'اختر جلسة واحدة على الأقل',
  );

  await settingsTab(page, 'notifications');
  await page.locator('[data-telegram-generate]').click();
  await expect(page.locator('[data-command]')).toHaveText(/^\/start \S+$/);

  // P5: the mock broker is a connected demo account, so semi-auto can be chosen.
  await settingsTab(page, 'execution');
  await expect(page.locator('[data-broker]')).toContainText('تجريبي');
  await page.locator('input[value="semi_auto"]').check();
  await expect(page.locator('app-toast')).toContainText('شبه آلي');

  // The demo user starts with 2FA on: turn it off, then on again.
  await settingsTab(page, 'security');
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
  await settingsTab(page, 'strategies');
  const item = page.locator('[data-strategy="london_breakout"]');
  await item.getByLabel('مفعّلة').uncheck();
  await item.locator('[type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم حفظ');
  await expect(page.locator('[data-strategy="london_breakout"]')).toContainText('أوقفها المستخدم');
});

test('settings: live rules start from the tested values and can be changed', async ({ page }) => {
  await open(page, '/settings.html');
  await settingsTab(page, 'strategies');
  await page.locator('[data-strategy-pick="ai_scalper"]').click();
  const item = page.locator('[data-strategy="ai_scalper"]');
  const rules = item.locator('[data-rules]');
  await expect(rules.locator('[name="rule:exit_mode"]')).toHaveValue('partial');
  await expect(rules.locator('[name="rule:time_stop_bars"]')).toHaveValue('36');
  await expect(rules.locator('.rules-note')).toBeHidden();

  await rules.locator('[name="rule:exit_mode"]').selectOption('tp2');
  await rules.locator('[name="rule:time_stop_bars"]').fill('');
  await expect(rules.locator('[data-partial-only]')).toBeHidden();
  await expect(rules.locator('.rules-note')).toContainText('المختبَر «36 شمعة');
  await item.locator('[type="submit"]').click();
  await expect(page.locator('app-toast')).toContainText('تم حفظ');
  const saved = page.locator('[data-strategy="ai_scalper"] [data-rules]');
  await expect(saved.locator('[name="rule:exit_mode"]')).toHaveValue('tp2');
  await expect(saved.locator('[name="rule:time_stop_bars"]')).toHaveValue('');

  await saved.getByRole('button', { name: 'استعادة القيم المختبَرة' }).click();
  await expect(saved.locator('[name="rule:exit_mode"]')).toHaveValue('partial');
  await expect(saved.locator('.rules-note')).toBeHidden();

  await saved.locator('[name="rule:max_trades_per_day"]').fill('0');
  await page.locator('[data-strategy="ai_scalper"] [type="submit"]').click();
  await expect(page.locator('[data-strategy="ai_scalper"] [data-error]')).toContainText(
    'عدد صحيح بين 1 و',
  );
});

// --- Admin (P4-T20) --------------------------------------------------------------------------

test('admin: services, data freshness and users', async ({ page }) => {
  const errors = await open(page, '/admin.html');
  await expect(page.locator('[data-services] [data-service]')).toHaveCount(6);
  await expect(page.locator('[data-services]')).toContainText('بدون توكن');
  await expect(page.locator('[data-service="scheduler"]')).toHaveAttribute('data-state', 'down');
  await expect(page.locator('[data-service="scheduler"]')).toContainText('متوقف');
  await expect(page.locator('[data-service="database"]')).toContainText('1.4 ms'); // from /health
  await expect(page.locator('[data-tile="services"]')).toContainText('5/6');
  await expect(page.locator('[data-sources] [data-source]')).toHaveCount(5);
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

test('admin: AI usage by feature with the budget meter, learning suggestions', async ({ page }) => {
  const errors = await open(page, '/admin.html');
  // Let the first load finish: WebKit reports module imports aborted by a navigation as errors.
  await page.waitForLoadState('networkidle');
  // The alerts bell links here: the card is scrolled to once the data is in.
  await page.goto('/admin.html?mock=1&from=bell#admin-learning');
  const ai = page.locator('[data-ai]');
  await expect(ai.locator('[data-feature]')).toHaveCount(3);
  await expect(ai.locator('[data-feature="explain"]')).toContainText('شرح الإشارات');
  await expect(ai.locator('[data-feature="explain"]')).toContainText('$0.52');
  await expect(ai.locator('[role="meter"]')).toHaveAttribute('aria-valuenow', '1.37');
  await expect(ai.locator('[data-flag="macro_filter"]')).toContainText('متوقفة');
  const learning = page.locator('#admin-learning');
  await expect(learning).toBeInViewport();
  await expect(learning.locator('[data-learning-suggestions] li')).toHaveCount(1);
  await expect(learning.locator('[data-learning-suggestions]')).toContainText(
    'لا توجد عينات كافية',
  );
  await learning.getByText('التقرير الكامل').click();
  await expect(learning.locator('[data-learning]')).toContainText('قرار الدخول');
  expect(errors).toEqual([]);
});

test('status page: the verdict and each check from /health, in English too', async ({ page }) => {
  const errors = await open(page, '/status.html');
  await expect(page.locator('[data-overall-box]')).toHaveAttribute('data-state', 'up');
  await expect(page.locator('[data-overall]')).toHaveText('كل الخدمات تعمل');
  await expect(page.locator('[data-check]')).toHaveCount(2);
  await expect(page.locator('[data-check="database"]')).toContainText('1.4 ms');
  await page.locator('[data-lang]').click();
  await expect(page.locator('html')).toHaveAttribute('dir', 'ltr');
  await expect(page.locator('[data-overall]')).toHaveText('All services are running');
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
  await expect(page.locator('[data-market]')).toContainText('Session');
  await expect(page.locator('[data-next]')).toContainText('Open signal to execute');
  await page.locator('.topbar-actions .icon-btn').first().click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', /dark|light/);
});
