// Sign in (P4-T13): e-mail + password, then a 6-digit or backup code when 2FA is on.
import { api } from '../core/api.js';
import { errorText, safeNext } from '../core/auth.js';
import { boot } from '../core/boot.js';
import {
  EMAIL_RE,
  clearFieldErrors,
  initRevealButtons,
  setFieldError,
  setFormError,
  whileBusy,
} from '../core/forms.js';
import { getLanguage, setLanguage, t } from '../core/i18n.js';

await boot({ realtime: false, requireAuth: false });

const $ = (sel) => document.querySelector(sel);
const params = new URLSearchParams(location.search);
const next = safeNext(params.get('next'));
const loginForm = $('[data-login-form]');
const codeForm = $('[data-code-form]');
const email = $('#login-email');
const password = $('#login-password');
const code = $('#login-code');
let challenge = null;

$('[data-lang]').addEventListener('click', () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'));
initRevealButtons();
// Submit stays disabled in the HTML until this script handles it (no native GET submit).
for (const b of document.querySelectorAll('[type="submit"]')) b.disabled = false;

if (params.has('logged_out')) {
  const notice = $('[data-notice]');
  notice.textContent = t('auth.logged_out');
  notice.hidden = false;
}

// Already signed in? Go straight on (no refresh attempt, so no redirect loop).
api
  .get('/me', { retryOn401: false })
  .then(() => location.replace(next))
  .catch(() => email.focus());

function showStep(step) {
  loginForm.hidden = step !== 'password';
  codeForm.hidden = step !== 'code';
  (step === 'code' ? code : password).focus();
}

loginForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearFieldErrors(loginForm);
  setFormError($('[data-form-error]'), null);
  let invalid = null;
  if (!password.value) invalid = [password, t('auth.required')];
  if (!EMAIL_RE.test(email.value.trim())) invalid = [email, t('auth.invalid_email')];
  if (invalid) {
    setFieldError(...invalid);
    invalid[0].focus();
    return;
  }
  await whileBusy($('[data-submit]'), 'auth.submitting', async () => {
    try {
      const res = await api.post('/auth/login', {
        email: email.value.trim(),
        password: password.value,
      });
      if (res.two_factor_required) {
        challenge = res.challenge;
        code.value = '';
        showStep('code');
        return;
      }
      location.assign(next);
    } catch (err) {
      setFormError($('[data-form-error]'), errorText(err));
      password.select();
    }
  });
});

codeForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const codeError = $('[data-code-error]');
  setFormError(codeError, null);
  if (code.value.trim().length < 6) {
    setFormError(codeError, t('errors.INVALID_CODE'));
    code.focus();
    return;
  }
  await whileBusy($('[data-code-submit]'), 'auth.submitting', async () => {
    try {
      await api.post('/auth/login/2fa', { challenge, code: code.value.trim() });
      location.assign(next);
    } catch (err) {
      if (err.code === 'CHALLENGE_EXPIRED') {
        showStep('password');
        setFormError($('[data-form-error]'), errorText(err));
        return;
      }
      setFormError(codeError, errorText(err));
      code.select();
    }
  });
});

$('[data-back]').addEventListener('click', () => {
  challenge = null;
  showStep('password');
});
