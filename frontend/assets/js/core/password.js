// Password rules shared by the registration form and the mock API.
// Same rules as the server (app.core.security.password_problems), which has the final word.

export const MIN_LENGTH = 10;
export const RULES = ['too_short', 'needs_letter', 'needs_digit', 'contains_email'];

/** Codes of the rules the password breaks (empty = acceptable). */
export function passwordProblems(password, email = '') {
  const problems = [];
  if (password.length < MIN_LENGTH) problems.push('too_short');
  if (password.length > 128) problems.push('too_long');
  if (!/\p{L}/u.test(password)) problems.push('needs_letter');
  if (!/\d/.test(password)) problems.push('needs_digit');
  const local = email.split('@')[0].toLowerCase();
  if (local.length >= 4 && password.toLowerCase().includes(local)) problems.push('contains_email');
  return problems;
}

/** 0–4 for the meter: the rules met, plus one for length ≥ 14 or a symbol. */
export function passwordStrength(password, email = '') {
  if (!password) return 0;
  const problems = passwordProblems(password, email);
  const met = ['too_short', 'needs_letter', 'needs_digit'].filter((r) => !problems.includes(r));
  const bonus = password.length >= 14 || /[^\p{L}\d]/u.test(password) ? 1 : 0;
  const score = met.length + bonus;
  return problems.length ? Math.min(score, 2) : Math.min(score, 4);
}
