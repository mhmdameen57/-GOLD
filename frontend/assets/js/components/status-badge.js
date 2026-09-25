// <status-badge tone="success|danger|warning|info|neutral" pulse>Text</status-badge>
// Styling is attribute-driven in CSS; this class adds `status` for signal/trade states.
import { define } from '../core/dom.js';
import { t } from '../core/i18n.js';

const STATUS_TONES = {
  candidate: 'neutral',
  active: 'info',
  executed: 'info',
  open: 'success',
  partially_closed: 'success',
  closed: 'neutral',
  expired: 'neutral',
  cancelled: 'neutral',
  rejected: 'warning',
  failed: 'danger',
};

export class StatusBadge extends HTMLElement {
  /** Map a signal/trade status to a tone. */
  static toneFor(status) {
    return STATUS_TONES[status] ?? 'neutral';
  }

  /** Set tone + translated text from a signal/trade status. */
  set status(value) {
    this.setAttribute('tone', StatusBadge.toneFor(value));
    this.toggleAttribute('pulse', value === 'active' || value === 'open');
    this.textContent = t(`status.${value}`);
  }
}

define('status-badge', StatusBadge);
