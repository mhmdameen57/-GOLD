// <signal-card interactive>: one signal with direction, levels, confidence, reasons and validity.
// Set `card.signal = {...}` (API shape, see mocks/signals.json). With `interactive`, the whole card
// is clickable through a stretched button and fires `signal-select` with the signal as detail.
import { define, h, icon, onLanguageChange } from '../core/dom.js';
import { formatNumber, formatPercent, formatPrice, formatRelative } from '../core/format.js';
import { t } from '../core/i18n.js';
import './status-badge.js';

function primaryStrategy(signal) {
  const list = signal.strategies ?? [];
  return [...list].sort((a, b) => b.weight * b.confidence - a.weight * a.confidence)[0]?.name;
}

/** Reason params that are codes (not numbers) get translated too: session, side. */
function translateParams(params = {}) {
  const out = { ...params };
  if (out.session) out.session = t(`session.${out.session}`);
  if (out.side) out.side = t(`side.${out.side}`);
  return out;
}

function level(kind, label, value) {
  return h(
    'div',
    { class: 'level', dataset: { kind } },
    h('dt', {}, label),
    h('dd', { class: 'num' }, formatPrice(value)),
  );
}

export class SignalCard extends HTMLElement {
  #signal = null;
  #dispose = null;
  #timer = null;

  set signal(value) {
    this.#signal = value;
    if (this.isConnected) this.render();
  }

  get signal() {
    return this.#signal;
  }

  connectedCallback() {
    this.#dispose = onLanguageChange(() => this.render());
    // Keep "expires in …" fresh.
    this.#timer = setInterval(() => this.#renderValidity(), 30000);
    this.render();
  }

  disconnectedCallback() {
    this.#dispose?.();
    clearInterval(this.#timer);
  }

  #validityText() {
    const s = this.#signal;
    const until = new Date(s.valid_until).getTime();
    if (!['active', 'candidate'].includes(s.status)) return null;
    return until > Date.now()
      ? t('signal.expires', { time: formatRelative(until) })
      : t('signal.expired', { time: formatRelative(until) });
  }

  #renderValidity() {
    const el = this.querySelector('[data-validity]');
    if (el && this.#signal) el.textContent = this.#validityText() ?? '';
  }

  render() {
    const s = this.#signal;
    if (!s) {
      this.replaceChildren();
      return;
    }
    const isBuy = s.direction === 'BUY';
    const strategy = primaryStrategy(s);
    const badge = document.createElement('status-badge');
    badge.status = s.status;

    const openButton = this.hasAttribute('interactive')
      ? h(
          'button',
          {
            type: 'button',
            class: 'signal-open',
            onClick: () =>
              this.dispatchEvent(new CustomEvent('signal-select', { detail: s, bubbles: true })),
          },
          h('span', { class: 'visually-hidden' }, t('signal.open_details')),
        )
      : null;

    const reasons = (s.reasons ?? []).slice(0, 3);

    this.replaceChildren(
      h(
        'article',
        { class: 'signal', 'aria-label': `${t(`direction.${s.direction}`)} ${s.timeframe}` },
        h(
          'header',
          { class: 'signal-head' },
          h(
            'span',
            { class: 'direction', dataset: { dir: s.direction } },
            icon(isBuy ? 'arrow-up' : 'arrow-down'),
            t(`direction.${s.direction}`),
          ),
          h(
            'span',
            { class: 'signal-meta' },
            h('span', { class: 'num' }, s.timeframe),
            strategy ? ` · ${t(`strategy.${strategy}`)}` : '',
          ),
          badge,
          openButton,
        ),
        h(
          'dl',
          { class: 'signal-levels' },
          level('entry', `${t('signal.entry')} · ${t(`entry_type.${s.entry_type}`)}`, s.entry),
          level('sl', t('signal.stop_loss'), s.stop_loss),
          (s.take_profits ?? []).map((tp, i) =>
            level('tp', t('signal.take_profit', { n: i + 1 }), tp),
          ),
        ),
        s.status === 'rejected' && s.reject_reason
          ? h('p', { class: 'signal-reject' }, t(`reject.${s.reject_reason}`))
          : null,
        reasons.length
          ? h(
              'ul',
              { class: 'signal-reasons', role: 'list' },
              reasons.map((r) => h('li', {}, t(`reason.${r.code}`, translateParams(r.params)))),
            )
          : null,
        h(
          'footer',
          { class: 'signal-foot' },
          h(
            'span',
            { class: 'confidence' },
            t('signal.confidence'),
            h(
              'span',
              {
                class: 'confidence-bar',
                role: 'meter',
                'aria-valuemin': 0,
                'aria-valuemax': 100,
                'aria-valuenow': Math.round(s.confidence * 100),
                'aria-label': t('signal.confidence'),
              },
              h('span', { style: { '--value': `${Math.round(s.confidence * 100)}%` } }),
            ),
            h('span', { class: 'num' }, formatPercent(s.confidence, { digits: 0 })),
          ),
          h(
            'span',
            {},
            `${t('signal.risk_reward')} `,
            h('span', { class: 'num' }, formatNumber(s.risk_reward)),
          ),
          h('span', { dataset: { validity: '' } }, this.#validityText() ?? ''),
        ),
      ),
    );
  }
}

define('signal-card', SignalCard);
