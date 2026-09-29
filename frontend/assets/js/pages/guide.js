// User guide: static sections translated through data-i18n, plus a position size calculator
// that mirrors backend/app/risk/sizing.py (0.01 lot steps, 100 oz per lot, rounded down).
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { onLanguageChange } from '../core/dom.js';
import { formatMoney, formatNumber, formatPercent } from '../core/format.js';
import { t } from '../core/i18n.js';

await boot();

const CONTRACT = 100;
const STEP = 0.01;
const MAX_RISK = 2;

const form = document.querySelector('[data-calc]');
const out = (name) => form.querySelector(`[data-out="${name}"]`);
const verdict = form.querySelector('[data-verdict]');

/** Lots for a balance, risk % and stop distance — 0 when even the minimum lot is too big. */
function positionSize(balance, riskPercent, stop) {
  const budget = (balance * riskPercent) / 100;
  // The epsilon absorbs float noise (0.29999… lots must still floor to 0.29, not 0.28).
  const lots = Math.floor(budget / (stop * CONTRACT) / STEP + 1e-9) * STEP;
  return { budget, lots: lots >= STEP ? lots : 0 };
}

function render() {
  const balance = Number(form.balance.value);
  const risk = Number(form.risk.value);
  const stop = Number(form.stop.value);
  const valid = balance > 0 && stop > 0 && risk >= 0.1 && risk <= MAX_RISK;
  verdict.classList.remove('banner-danger', 'banner-success');
  if (!valid) {
    for (const k of ['budget', 'lots', 'min']) out(k).textContent = '—';
    verdict.textContent = t('guide.calc.invalid');
    verdict.classList.add('banner-danger');
    return;
  }
  const { budget, lots } = positionSize(balance, risk, stop);
  const minLotLoss = STEP * CONTRACT * stop;
  out('budget').textContent = formatMoney(budget);
  out('lots').textContent = formatNumber(lots);
  out('min').textContent = formatMoney(minLotLoss / (risk / 100));
  if (lots > 0) {
    verdict.textContent = t('guide.calc.ok', {
      lots: formatNumber(lots),
      loss: formatMoney(lots * CONTRACT * stop),
    });
    verdict.classList.add('banner-success');
  } else {
    verdict.textContent = t('guide.calc.too_small', {
      loss: formatMoney(minLotLoss),
      pct: formatPercent(minLotLoss / balance),
    });
    verdict.classList.add('banner-danger');
  }
}

form.addEventListener('input', render);
form.addEventListener('submit', (e) => e.preventDefault());
onLanguageChange(render);

// Start from the account's own balance and risk; the defaults stay if settings can't be read.
try {
  const settings = await api.get('/settings');
  form.balance.value = settings.account_balance;
  form.risk.value = settings.risk_percent;
} catch {
  /* keep the defaults */
}
render();
