// Small render helpers shared by the pages. Direction and P/L always carry text or a sign,
// never colour alone (P4-T21).
import { h, icon } from './dom.js';
import { formatDateTime, formatMoney, formatR, formatRelative } from './format.js';
import { t } from './i18n.js';

/** ▲ Buy / ▼ Sell with the direction colour. */
export function directionLabel(direction) {
  const buy = direction === 'BUY';
  return h(
    'span',
    { class: `direction-label ${buy ? 'text-buy' : 'text-sell'}` },
    icon(buy ? 'arrow-up' : 'arrow-down'),
    t(`direction.${direction}`),
  );
}

function tone(value) {
  if (typeof value !== 'number' || value === 0) return '';
  return value > 0 ? 'pnl-pos' : 'pnl-neg';
}

/** "+$120.50" / "-$42.10" coloured by sign. */
export function money(value) {
  return h('span', { class: `num ${tone(value)}` }, formatMoney(value, { sign: true }));
}

export function rMultiple(value) {
  return h('span', { class: `num ${tone(value)}` }, formatR(value));
}

// A signed number with its unit: "+0.41R", "-0.12", "$10.00", "67%", "15:30", "2026-12-11".
// Never inside a word: the 1 of "H1" or "M15" stays part of its label.
const NUMBER_TOKEN = /((?<![\p{L}\p{N}_])[+\-−]?\$?\d(?:\d|[.,:/-](?=\d))*(?:%|R\b)?)/u;

/**
 * Free text (server reports) with every number isolated as LTR, so Arabic sentences show
 * "+0.41R" and "67%" instead of the bidi-reordered "0.41R+" and "%67". Returns nodes for h().
 */
export function bidiText(text) {
  return String(text ?? '')
    .split(NUMBER_TOKEN)
    .map((part, i) => (i % 2 ? h('span', { class: 'num' }, part) : part))
    .filter((part) => part !== '');
}

/** <time> with a relative label and the full date as tooltip. */
export function timeAgo(iso) {
  if (!iso) return h('span', { class: 'muted' }, '—');
  // Past events only: a source clock a few seconds ahead of ours (e.g. the broker's) is "now".
  const at = Math.min(new Date(iso).getTime(), Date.now());
  return h('time', { datetime: iso, title: formatDateTime(iso) }, formatRelative(at));
}

export function badge(tone, text) {
  const el = document.createElement('status-badge');
  el.setAttribute('tone', tone);
  el.textContent = text;
  return el;
}

export function statusBadge(status) {
  const el = document.createElement('status-badge');
  el.status = status;
  return el;
}

export const strategyName = (name) => (name ? t(`strategy.${name}`) : '—');

// Paper until the execution worker is connected to a broker; then the page shows that account.
const MODE_BANNER = {
  paper: ['common.paper_mode', 'banner-info'],
  demo: ['dashboard.demo_account', 'banner-info'],
  live: ['dashboard.live_account', 'banner-warning'],
};

/** The banner saying whose numbers the page shows: paper, demo or the real account. */
export function setModeBanner(el, mode, account) {
  const [key, toneClass] = MODE_BANNER[mode] ?? MODE_BANNER.paper;
  el.removeAttribute('data-i18n'); // the text now follows the account, not the static key
  el.className = `banner ${toneClass}`;
  el.textContent = t(key, { account: account ?? '' });
}

/** Show a banner element (role set in HTML) with text, or hide it. */
export function setBanner(el, text) {
  el.hidden = !text;
  if (text) el.textContent = text;
}
