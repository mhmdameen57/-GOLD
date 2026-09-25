// Registration (P4-T13): live password rules + strength, confirmation, mandatory disclaimer.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import {
  EMAIL_RE,
  clearFieldErrors,
  initRevealButtons,
  setFieldError,
  setFormError,
  whileBusy,
} from '../core/forms.js';
import { getLanguage, setLanguage, t } from '../core/i18n.js';
import { RULES, passwordProblems, passwordStrength } from '../core/password.js';

await boot({ realtime: false, requireAuth: false });

const $ = (sel) => document.querySelector(sel);
const form = $('[data-register-form]');
const email = $('#reg-email');
const password = $('#reg-password');
const confirm = $('#reg-confirm');
const disclaimer = form.elements.disclaimer;
const disclaimerError = $('#reg-disclaimer-error');
const formError = $('[data-form-error]');

$('[data-lang]').addEventListener('click', () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'));
initRevealButtons();
// Submit stays disabled in the HTML until this script handles it (no native GET submit).
$('[data-submit]').disabled = false;
email.focus();

function renderRules() {
  const mail = email.value.trim();
  const problems = passwordProblems(password.value, mail);
  $('[data-rules]').replaceChildren(
    ...RULES.map((rule) => {
      const ok = Boolean(password.value) && !problems.includes(rule);
      return h(
        'li',
        { dataset: { ok: String(ok) } },
        icon(ok ? 'check' : 'dot'),
        h('span', {}, t(`auth.rule_${rule}`)),
      );
    }),
  );
  const level = passwordStrength(password.value, mail);
  $('[data-strength]').dataset.strength = String(level);
  $('[data-strength-text]').textContent = password.value
    ? t('auth.strength', { level: t(`auth.strength_${level}`) })
    : '';
}

document.addEventListener('languagechange', renderRules);
password.addEventListener('input', renderRules);
email.addEventListener('input', renderRules);
renderRules();

function setDisclaimerError(message) {
  disclaimer.setAttribute('aria-invalid', message ? 'true' : 'false');
  disclaimerError.textContent = message ?? '';
  disclaimerError.hidden = !message;
}

/** [[element, message], …] for every invalid field, in form order. */
function validate() {
  const errors = [];
  const mail = email.value.trim();
  if (!EMAIL_RE.test(mail)) errors.push([email, t('auth.invalid_email')]);
  const problems = passwordProblems(password.value, mail);
  if (problems.length) errors.push([password, t(`auth.rule_${problems[0]}`)]);
  if (confirm.value !== password.value) errors.push([confirm, t('auth.passwords_mismatch')]);
  if (!disclaimer.checked) errors.push([disclaimer, t('errors.DISCLAIMER_REQUIRED')]);
  return errors;
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearFieldErrors(form);
  setDisclaimerError(null);
  setFormError(formError, null);
  const errors = validate();
  if (errors.length) {
    for (const [input, message] of errors) {
      if (input === disclaimer) setDisclaimerError(message);
      else if (input === password) {
        // The rule list under the field already shows which rule fails.
        password.setAttribute('aria-invalid', 'true');
        setFormError(formError, message);
      } else setFieldError(input, message);
    }
    errors[0][0].focus();
    return;
  }
  await whileBusy($('[data-submit]'), 'auth.submitting', async () => {
    try {
      await api.post('/auth/register', {
        email: email.value.trim(),
        password: password.value,
        disclaimer_accepted: true,
      });
      location.assign('/');
    } catch (err) {
      const problems = err.details?.problems;
      setFormError(formError, problems?.length ? t(`auth.rule_${problems[0]}`) : errorText(err));
      if (err.code === 'EMAIL_TAKEN') setFieldError(email, errorText(err));
    }
  });
});
