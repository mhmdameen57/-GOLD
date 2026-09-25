// Toast notifications. Usage: toast(t('kill.activated'), { type: 'success' })
// Timers pause while hovered or focused so messages can be read (WCAG 2.2.1).
import { define, h, icon } from '../core/dom.js';
import { t } from '../core/i18n.js';

export class AppToast extends HTMLElement {
  connectedCallback() {
    this.setAttribute('role', 'region');
    this.setAttribute('aria-live', 'polite');
    this.setAttribute('aria-label', 'Notifications');
  }

  show(message, { type = 'info', timeout = type === 'error' ? 8000 : 5000 } = {}) {
    let timer = null;
    const dismiss = () => {
      clearTimeout(timer);
      el.remove();
    };
    const start = () => {
      if (timeout > 0) timer = setTimeout(dismiss, timeout);
    };

    const el = h(
      'div',
      { class: 'toast', role: type === 'error' ? 'alert' : 'status', dataset: { type } },
      h('div', { class: 'toast-message' }, message),
      h(
        'button',
        { type: 'button', class: 'icon-btn', 'aria-label': t('common.close'), onClick: dismiss },
        icon('close'),
      ),
    );
    el.addEventListener('mouseenter', () => clearTimeout(timer));
    el.addEventListener('mouseleave', start);
    el.addEventListener('focusin', () => clearTimeout(timer));
    el.addEventListener('focusout', start);

    this.append(el);
    start();
    return dismiss;
  }
}

define('app-toast', AppToast);

export function toast(message, options) {
  let container = document.querySelector('app-toast');
  if (!container) {
    container = document.createElement('app-toast');
    document.body.append(container);
  }
  return container.show(message, options);
}
