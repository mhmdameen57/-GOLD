// <kill-switch>: always visible in the top bar (FR-RSK-10, FR-UI-09).
// Activation asks for confirmation and optionally closes all positions; state lives in the store
// and is kept in sync by the `killswitch.changed` WebSocket event (wired in boot.js).
import { api } from '../core/api.js';
import { define, h, icon, onLanguageChange } from '../core/dom.js';
import { t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { confirmDialog } from './app-modal.js';
import { toast } from './app-toast.js';

export class KillSwitch extends HTMLElement {
  #button = null;
  #label = null;
  #disposers = [];

  connectedCallback() {
    this.#label = h('span', { class: 'kill-label' });
    this.#button = h(
      'button',
      { type: 'button', class: 'btn btn-danger btn-sm', onClick: () => this.#onClick() },
      icon('power'),
      this.#label,
    );
    this.replaceChildren(this.#button);
    this.#disposers.push(
      store.subscribe('killSwitch', () => this.#render(), { immediate: true }),
      onLanguageChange(() => this.#render()),
    );
    this.#sync();
  }

  disconnectedCallback() {
    this.#disposers.forEach((d) => d());
    this.#disposers = [];
  }

  get active() {
    return Boolean(store.get('killSwitch')?.active);
  }

  async #sync() {
    try {
      store.set('killSwitch', await api.get('/kill-switch'));
    } catch {
      // Endpoint arrives in P3; until then the local state is used.
    }
  }

  #render() {
    const active = this.active;
    this.toggleAttribute('data-active', active);
    this.#label.textContent = active ? t('kill.active') : t('kill.activate');
    this.#button.setAttribute('aria-pressed', String(active));
    // On narrow screens the label is hidden, so the accessible name must come from aria-label.
    this.#button.setAttribute('aria-label', this.#label.textContent);
  }

  async #onClick() {
    const activating = !this.active;
    const closeBox = h('input', { type: 'checkbox', name: 'close_positions' });
    const confirmed = await confirmDialog(
      activating
        ? {
            title: t('kill.activate_title'),
            body: t('kill.activate_body'),
            content: h('label', { class: 'checkbox' }, closeBox, t('kill.close_positions')),
            confirmText: t('kill.activate_confirm'),
            danger: true,
            opener: this.#button,
          }
        : {
            title: t('kill.deactivate_title'),
            body: t('kill.deactivate_body'),
            confirmText: t('kill.deactivate_confirm'),
            opener: this.#button,
          },
    );
    if (!confirmed) return;

    this.#button.setAttribute('aria-busy', 'true');
    this.#button.disabled = true;
    try {
      const state = await api.post('/kill-switch', {
        active: activating,
        close_positions: activating && closeBox.checked,
      });
      store.set('killSwitch', state);
      toast(activating ? t('kill.activated') : t('kill.deactivated'), {
        type: activating ? 'warning' : 'success',
      });
    } catch (err) {
      toast(err.message || t('common.error_generic'), { type: 'error' });
    } finally {
      this.#button.removeAttribute('aria-busy');
      this.#button.disabled = false;
    }
  }
}

define('kill-switch', KillSwitch);
