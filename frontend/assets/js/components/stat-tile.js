// <stat-tile label-key="gallery.balance" value="$10,250.00" delta="+1.2%" tone="positive" hint-key="…">
// `label`/`hint` accept literal text; `label-key`/`hint-key` are translated.
import { define, h, onLanguageChange } from '../core/dom.js';
import { t } from '../core/i18n.js';

export class StatTile extends HTMLElement {
  static observedAttributes = ['label', 'label-key', 'value', 'delta', 'tone', 'hint', 'hint-key'];
  #dispose = null;

  connectedCallback() {
    this.#dispose = onLanguageChange(() => this.render());
    this.render();
  }

  disconnectedCallback() {
    this.#dispose?.();
  }

  attributeChangedCallback() {
    if (this.isConnected) this.render();
  }

  #text(attr) {
    const key = this.getAttribute(`${attr}-key`);
    return key ? t(key) : this.getAttribute(attr);
  }

  render() {
    const delta = this.getAttribute('delta');
    const hint = this.#text('hint');
    // replaceChildren() would render null as the text "null", so drop empty parts first.
    const parts = [
      h('div', { class: 'stat-label' }, this.#text('label') ?? ''),
      h('div', { class: 'stat-value num' }, this.getAttribute('value') ?? '—'),
      delta ? h('div', { class: 'stat-delta num' }, delta) : null,
      hint ? h('div', { class: 'stat-hint' }, hint) : null,
    ];
    this.replaceChildren(...parts.filter(Boolean));
  }
}

define('stat-tile', StatTile);
