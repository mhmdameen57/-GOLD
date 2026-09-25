// <app-modal> wraps a native <dialog> opened with showModal(): the rest of the page becomes
// inert, focus stays inside, Esc closes. Focus returns to the opener afterwards.
import { define, h } from '../core/dom.js';
import { t } from '../core/i18n.js';

let seq = 0;

export class AppModal extends HTMLElement {
  /**
   * Open a confirm dialog. Resolves true when confirmed, false on cancel/Esc.
   * `content` is an optional extra Node (e.g. a checkbox) placed under the body text.
   */
  open({ title, body, content = null, confirmText, cancelText, danger = false, opener = null }) {
    const id = `modal-title-${++seq}`;
    // Safari does not focus a button on click, so callers pass the opener explicitly.
    opener ??= document.activeElement;

    const cancel = h(
      'button',
      { type: 'submit', value: 'cancel', class: 'btn btn-secondary', autofocus: danger },
      cancelText ?? t('common.cancel'),
    );
    const confirm = h(
      'button',
      {
        type: 'submit',
        value: 'confirm',
        class: danger ? 'btn btn-danger' : 'btn',
        autofocus: !danger,
      },
      confirmText ?? t('common.confirm'),
    );

    const dialog = h(
      'dialog',
      { class: 'modal', 'aria-labelledby': id },
      h(
        'form',
        { method: 'dialog' },
        h(
          'div',
          { class: 'modal-body' },
          h('h2', { class: 'modal-title', id }, title),
          body ? h('p', { class: 'muted' }, body) : null,
          content,
        ),
        h('div', { class: 'modal-actions' }, cancel, confirm),
      ),
    );

    this.replaceChildren(dialog);
    return new Promise((resolve) => {
      dialog.addEventListener(
        'close',
        () => {
          resolve(dialog.returnValue === 'confirm');
          this.replaceChildren();
          if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
        },
        { once: true },
      );
      dialog.showModal();
    });
  }
}

define('app-modal', AppModal);

/** Convenience: open a confirm dialog without placing <app-modal> in the page yourself. */
export async function confirmDialog(options) {
  const modal = document.createElement('app-modal');
  document.body.append(modal);
  try {
    return await modal.open(options);
  } finally {
    modal.remove();
  }
}
