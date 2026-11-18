// Profit lock rules (app.risk.profit_lock) as text and as client-side checks, shared by the
// settings and backtest pages. A lock is { levels: [[trigger, locked], …], unit: 'R'|'pips',
// trail }: at each trigger the stop moves to entry + locked; with trail it keeps stepping on past
// the last level by the spacing of the last two triggers.
import { formatMoney, formatNumber } from './format.js';
import { t } from './i18n.js';

export const PIP = 0.1; // XAUUSD: 1 pip = $0.10 of price

/** Spacing of the trailing steps (same rule as ProfitLock.step). */
export function lockStep(levels) {
  const [t1, a1] = levels.at(-1);
  return levels.length > 1 ? t1 - levels.at(-2)[0] : t1 - a1;
}

/** Why these levels are invalid (translated), or null — same rules as check_levels. */
export function levelsProblem(levels) {
  for (const [i, [trigger, locked]] of levels.entries()) {
    if (!(locked >= 0 && locked < trigger)) return t('lock.err_below', { n: i + 1 });
    if (i && (trigger <= levels[i - 1][0] || locked < levels[i - 1][1])) {
      return t('lock.err_order', { n: i + 1, prev: i });
    }
  }
  return null;
}

export function describeLock(lock) {
  if (!lock?.levels?.length) return t('lock.off');
  const amount = (v) =>
    lock.unit === 'pips'
      ? `${formatNumber(v)} pip (${formatMoney(v * PIP)})`
      : `${formatNumber(v)}R`;
  const parts = lock.levels.map(([trigger, locked]) =>
    t('lock.level', {
      trigger: amount(trigger),
      stop: locked === 0 ? t('lock.at_entry') : t('lock.profit', { value: amount(locked) }),
    }),
  );
  if (lock.trail) parts.push(t('lock.steps', { step: amount(lockStep(lock.levels)) }));
  return parts.join(' · ');
}
