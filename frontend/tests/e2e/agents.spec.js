// Agents committee against the mock API: the verdict in the signal details (beside the list on
// wide screens, in the drawer on phones) and the admin card (mode, keys, enter vs skip, edge).
import AxeBuilder from '@axe-core/playwright';
import { expect, test } from '@playwright/test';

/** Open a page in mock mode and collect console errors. */
async function open(page, path) {
  const errors = [];
  page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
  page.on('pageerror', (e) => errors.push(e.message));
  const [base, hash = ''] = path.split('#');
  const sep = base.includes('?') ? '&' : '?';
  await page.goto(`${base}${sep}mock=1${hash ? `#${hash}` : ''}`);
  return errors;
}

async function expectNoHorizontalScroll(page) {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
}

async function seriousAxe(page, selector) {
  const results = await new AxeBuilder({ page }).include(selector).analyze();
  return results.violations
    .filter((v) => ['serious', 'critical'].includes(v.impact))
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`);
}

const agents = (page) => page.locator('[data-agents][aria-busy="false"]');

test('signal details: the judge verdict in shadow mode and the four analysts', async ({ page }) => {
  const errors = await open(page, '/signals.html#sig-1001');
  const box = agents(page);
  await expect(box).toHaveAttribute('data-state', 'ready');
  const verdict = box.locator('.agents-verdict');
  await expect(verdict).toHaveAttribute('data-decision', 'enter');
  await expect(verdict).toContainText('دخول');
  await expect(verdict).toContainText(/72\u200e?%/);
  await expect(verdict).toContainText('وضع الظل');
  await expect(verdict.locator('[data-mode-note]')).toContainText(
    'سُجّل هذا الحكم للقياس فقط ولم يؤثّر على الإشارة',
  );
  await expect(verdict.locator('.agents-summary')).toContainText('الاتجاه صاعد');

  // Four analysts: a signed score with its stance in words, the key fields translated.
  const rows = box.locator('.agent-row');
  await expect(rows).toHaveCount(4);
  const regime = box.locator('.agent-row[data-stage="regime"]');
  await expect(regime).toHaveAttribute('data-stance', 'for');
  await expect(regime.locator('.agent-score')).toContainText('+0.6');
  await expect(regime.locator('.agent-score')).toContainText('يؤيد');
  await expect(regime.locator('[data-field="regime"]')).toContainText('اتجاه صاعد');
  await expect(regime.locator('[data-field="style_fit"]')).toContainText('جيدة');
  await expect(box.locator('.agent-row[data-stage="risk"] [data-field="size"]')).toContainText(
    'كامل',
  );

  // The analysis lines and the judge's case open on demand.
  const steps = regime.locator('details');
  await expect(steps.locator('.agent-notes')).toBeHidden();
  await steps.locator('summary').click();
  await expect(steps.locator('.agent-notes li')).toHaveCount(3);
  await expect(steps.locator('.agent-notes')).toHaveAttribute('dir', 'ltr');
  const judge = verdict.locator('details');
  await judge.locator('summary').click();
  await expect(judge.locator('[data-case="for"] li')).toHaveCount(3);
  await expect(judge.locator('[data-case="against"] li')).toHaveCount(1);

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
  // Last: axe injects its own script and styles, which the page's CSP reports.
  expect(await seriousAxe(page, '[data-agents]')).toEqual([]);
});

test('signal details: a skip with an analyst that timed out, a judge with no verdict, none', async ({
  page,
}) => {
  const errors = await open(page, '/signals.html#sig-1000');
  let box = agents(page);
  await expect(box.locator('.agents-verdict')).toHaveAttribute('data-decision', 'skip');
  await expect(box.locator('.agents-verdict')).toContainText('تخطٍّ');
  const news = box.locator('.agent-row[data-stage="news"]');
  await expect(news).toHaveAttribute('data-stance', 'unavailable');
  await expect(news).toContainText('لم يُجب');
  await expect(news).toContainText('انتهت المهلة');
  await expect(box.locator('.agent-row[data-stage="regime"]')).toHaveAttribute(
    'data-stance',
    'against',
  );
  await expect(box.locator('.agent-row[data-stage="regime"] .agent-score')).toContainText('يعارض');
  await expect(box.locator('.agent-row[data-stage="risk"] .agent-score')).toContainText('محايد');
  await expect(box.locator('.agent-flag').first()).toBeVisible();

  // The judge itself did not answer (budget): no verdict, the reason in words.
  await page.goto('/signals.html?mock=1#sig-0990');
  box = agents(page);
  await expect(box.locator('.agents-verdict')).toHaveAttribute('data-decision', 'unavailable');
  await expect(box.locator('.agents-verdict')).toContainText('لا حكم');
  await expect(box.locator('.agents-verdict')).toContainText('ميزانيته الشهرية');
  await expect(box.locator('.agent-row[data-stage="risk"]')).toContainText('لا يوجد مفتاح API');

  // A rejected signal was never reviewed.
  await page.goto('/signals.html?mock=1#sig-0996');
  box = agents(page);
  await expect(box).toHaveAttribute('data-state', 'none');
  await expect(box).toContainText('لم تراجع لجنة الوكلاء هذه الإشارة');
  expect(errors).toEqual([]);
});

test('signal details: the committee request fails, retry loads the verdict', async ({ page }) => {
  // Only the first page load fails; the retry below runs without the switch.
  await page.addInitScript(() => localStorage.setItem('mock_agents', 'error'));
  await open(page, '/signals.html#sig-1001');
  const box = agents(page);
  await expect(box).toHaveAttribute('data-state', 'error');
  await expect(box.getByRole('alert')).toContainText('تعذّر تحميل حكم لجنة الوكلاء');
  // The rest of the details are still there.
  await expect(page.locator('[data-signal-detail="sig-1001"] .ladder')).toBeVisible();
  await page.evaluate(() => localStorage.removeItem('mock_agents'));
  await box.getByRole('button', { name: 'إعادة المحاولة' }).click();
  await expect(agents(page)).toHaveAttribute('data-state', 'ready');
  await expect(page.locator('[data-agents] .agent-row')).toHaveCount(4);
});

test('signal details: a non-admin sees the verdict too; English labels', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('mock_role', 'user');
    localStorage.setItem('lang', 'en');
  });
  const errors = await open(page, '/signals.html#sig-1000');
  const box = agents(page);
  await expect(box.locator('.agents-verdict')).toContainText('Skip');
  await expect(box.locator('.agents-verdict')).toContainText('Shadow mode');
  await expect(box.locator('.agent-row[data-stage="setup"]')).toContainText('Weak');
  await expect(box.locator('.agent-row[data-stage="news"]')).toContainText('Timed out');
  expect(errors).toEqual([]);
});

test('admin: agents committee card — mode, keys, enter vs skip, edge, analysts', async ({
  page,
}) => {
  const errors = await open(page, '/admin.html');
  const card = page.locator('#admin-agents');
  await expect(card.locator('[data-agents-mode]')).toContainText('وضع الظل');
  await expect(card.locator('[data-agents-mode-note]')).toContainText('تسجّل حكمها فقط');
  await expect(card).toContainText('تمر الإشارة');

  // Stages: model and key status (own / shared / none), availability and latency.
  await expect(card.locator('[data-agent-stage]')).toHaveCount(5);
  await expect(card.locator('[data-agent-stage="regime"]')).toContainText('gemini-2.5-flash');
  await expect(card.locator('[data-agent-stage="regime"]')).toContainText('مفتاح خاص');
  await expect(card.locator('[data-agent-stage="setup"]')).toContainText('مفتاح مشترك');
  await expect(card.locator('[data-agent-stage="risk"]')).toContainText('بلا مفتاح');
  await expect(card.locator('[data-agent-stage="judge"]')).toContainText('gemini-2.5-pro');
  await expect(card.locator('[data-agent-stage="judge"]')).toContainText(/94\u200e?%/);
  await expect(card.locator('[data-agent-stage="judge"]')).toContainText('4.1');

  // Enter vs skip on the same levels.
  await expect(card.locator('tr[data-decision]')).toHaveCount(3);
  const enter = card.locator('tr[data-decision="enter"]');
  await expect(enter).toContainText('41');
  await expect(enter).toContainText(/55\u200e?%/);
  await expect(enter).toContainText('+0.31R');
  await expect(enter).toContainText('1.62');
  await expect(card.locator('tr[data-decision="skip"]')).toContainText('-0.18R');

  // Selection edge in plain words, and why gate mode must wait for 100 resolved verdicts.
  await expect(card.locator('[data-edge-value]')).toContainText('+0.49R');
  await expect(card.locator('.agents-edge')).toContainText('رفضه كان مفيداً');
  await expect(card.locator('.agents-edge [role="meter"]')).toHaveAttribute('aria-valuenow', '48');
  await expect(card.locator('[data-gate-advice]')).toContainText('100 حكم محسوم');

  // Analysts: supported vs not supported.
  await expect(card.locator('tr[data-analyst]')).toHaveCount(4);
  await expect(card.locator('tr[data-analyst="setup"]')).toContainText('+0.41R');
  await expect(card.locator('tr[data-analyst="setup"]')).toContainText('-0.09R');

  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
  // Last: axe injects its own script and styles, which the page's CSP reports.
  expect(await seriousAxe(page, '#admin-agents')).toEqual([]);
});

test('admin: agents committee card with no verdicts yet', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('mock_agents', 'empty'));
  const errors = await open(page, '/admin.html');
  const card = page.locator('#admin-agents');
  await expect(card.locator('[data-agents-empty]')).toContainText('لا توجد أحكام بعد');
  await expect(card.locator('[data-agent-stage]')).toHaveCount(5);
  await expect(card.locator('tr[data-decision]')).toHaveCount(0);
  await expect(card.locator('tr[data-analyst]')).toHaveCount(0);
  await expectNoHorizontalScroll(page);
  expect(errors).toEqual([]);
});
