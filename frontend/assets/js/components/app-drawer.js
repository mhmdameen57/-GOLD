// <app-drawer>: a side sheet on a native modal <dialog> (focus trap, Esc, inert background).
//   drawer.open({ title, content }) → Promise resolved when closed; drawer.update(content);
//   drawer.close(). It slides in from the inline-end edge, so it follows RTL/LTR.
import { define, h, icon } from '../core/dom.js';
import { t } from '../core/i18n.js';

let seq = 0;

export class AppDrawer extends HTMLElement {
  #dialog = null;
  #body = null;
  #title = null;

  get isOpen() {
    return Boolean(this.#dialog?.open);
  }

  open({ title, content, opener = document.activeElement }) {
    const id = `drawer-title-${++seq}`;
    this.#title = h('h2', { class: 'drawer-title', id }, title);
    this.#body = h('div', { class: 'drawer-body' }, content);
    this.#dialog = h(
      'dialog',
      { class: 'drawer', 'aria-labelledby': id },
      h(
        'header',
        { class: 'drawer-head' },
        this.#title,
        h(
          'button',
          {
            type: 'button',
            class: 'icon-btn',
            'aria-label': t('common.close'),
            onClick: () => this.close(),
          },
          icon('close'),
        ),
      ),
      this.#body,
    );
    // A click on the backdrop (outside the panel) closes it.
    this.#dialog.addEventListener('click', (e) => e.target === this.#dialog && this.close());
    this.replaceChildren(this.#dialog);
    return new Promise((resolve) => {
      this.#dialog.addEventListener(
        'close',
        () => {
          this.replaceChildren();
          this.#dialog = null;
          if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
          this.dispatchEvent(new CustomEvent('drawer-close'));
          resolve();
        },
        { once: true },
      );
      this.#dialog.showModal();
    });
  }

  update(content, title) {
    if (!this.#dialog) return;
    this.#body.replaceChildren(content);
    if (title) this.#title.textContent = title;
  }

  close() {
    this.#dialog?.close();
  }
}

define('app-drawer', AppDrawer);
