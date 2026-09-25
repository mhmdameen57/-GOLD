// Small form helpers: accessible field errors, busy submit buttons, password reveal.
import { icon } from './dom.js';
import { t } from './i18n.js';

/** Show (or clear with null) the error of one input; its <p id="…-error"> is linked by aria. */
export function setFieldError(input, message) {
  const box = document.getElementById(`${input.id}-error`);
  input.setAttribute('aria-invalid', message ? 'true' : 'false');
  if (box) {
    box.textContent = message ?? '';
    box.hidden = !message;
  }
}

export function clearFieldErrors(form) {
  for (const input of form.querySelectorAll('[aria-invalid="true"]')) setFieldError(input, null);
}

/** Show a form-level message in a role="alert" element (null hides it). */
export function setFormError(el, message) {
  el.textContent = message ?? '';
  el.hidden = !message;
}

/** Disable a submit button while `task` runs (no double submit) and show a busy label. */
export async function whileBusy(button, busyKey, task) {
  const label = button.textContent;
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  if (busyKey) button.textContent = t(busyKey);
  try {
    return await task();
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
    button.textContent = label;
  }
}

/** Buttons with data-reveal="<input id>" toggle a password between hidden and shown. */
export function initRevealButtons(root = document) {
  for (const btn of root.querySelectorAll('[data-reveal]')) {
    const input = document.getElementById(btn.dataset.reveal);
    const render = () => {
      const shown = input.type === 'text';
      btn.setAttribute('aria-pressed', String(shown));
      btn.replaceChildren(icon(shown ? 'eye-off' : 'eye'));
    };
    btn.addEventListener('click', () => {
      input.type = input.type === 'password' ? 'text' : 'password';
      render();
    });
    render();
  }
}

export const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
