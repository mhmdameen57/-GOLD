import assert from 'node:assert/strict';
import { test } from 'node:test';

import { errorText, safeNext } from '../../assets/js/core/auth.js';
import { _setDictionary } from '../../assets/js/core/i18n.js';
import { passwordProblems, passwordStrength } from '../../assets/js/core/password.js';
import { liveR, tradeResult } from '../../assets/js/core/pnl.js';

const long = {
  direction: 'BUY',
  entered: true,
  open_price: 2004.3,
  risk_per_unit: 4.3,
  remaining: 1,
  realized_r: 0,
  risk_amount: 50,
  state: 'open',
};

test('live R: a long exits at the bid, a short at the ask (same as the API)', () => {
  assert.equal(liveR(long, { bid: 2008.6, ask: 2008.9 }).toFixed(4), '1.0000');
  const short = { ...long, direction: 'SELL', open_price: 2010, risk_per_unit: 5 };
  assert.equal(liveR(short, { bid: 2004.7, ask: 2005 }), 1);
});

test('live R after a partial close adds the realised part', () => {
  const after = { ...long, remaining: 0.5, realized_r: 0.75 };
  const r = liveR(after, { bid: 2006.45, ask: 2006.75 });
  assert.ok(Math.abs(r - (0.75 + (0.5 * 2.15) / 4.3)) < 1e-9);
});

test('no fill, no price → unknown; closed trades keep their stored result', () => {
  assert.equal(liveR({ ...long, entered: false }, { bid: 1, ask: 1 }), null);
  assert.equal(liveR(long, null), null);
  assert.deepEqual(tradeResult({ ...long, state: 'closed', result_r: -1, pnl: -50 }, null), {
    r: -1,
    pnl: -50,
  });
  const live = tradeResult(long, { bid: 2008.6, ask: 2008.9 });
  assert.ok(Math.abs(live.r - 1) < 1e-9);
  assert.equal(live.pnl, 50);
});

test('password rules match the server', () => {
  assert.deepEqual(passwordProblems('short1'), ['too_short']);
  assert.deepEqual(passwordProblems('onlyletters-here'), ['needs_digit']);
  assert.deepEqual(passwordProblems('1234567890123'), ['needs_letter']);
  assert.deepEqual(passwordProblems('owner-2026-secret', 'owner@example.com'), ['contains_email']);
  assert.deepEqual(passwordProblems('كلمةسرطويلة2026'), []); // Arabic letters count
  assert.equal(passwordStrength(''), 0);
  assert.equal(passwordStrength('Goldbars-2026-x'), 4);
  assert.ok(passwordStrength('owner-2026-secret', 'owner@example.com') <= 2);
});

test('safeNext only allows same-origin paths', () => {
  assert.equal(safeNext('/trades.html?tab=closed'), '/trades.html?tab=closed');
  for (const bad of [
    '//evil.example',
    'https://evil.example',
    '/\\evil',
    '/login.html',
    null,
    '',
  ]) {
    assert.equal(safeNext(bad), '/');
  }
});

test('errorText translates known codes and the rate-limit wait', () => {
  _setDictionary('en', {
    common: { error_generic: 'Something went wrong' },
    errors: { INVALID_CODE: 'Wrong code', RATE_LIMITED: 'Try again in {minutes} min' },
  });
  assert.equal(errorText({ code: 'INVALID_CODE' }), 'Wrong code');
  assert.equal(
    errorText({ code: 'RATE_LIMITED', details: { retry_after: 125 } }),
    'Try again in 3 min',
  );
  assert.equal(errorText({ code: 'SOMETHING_NEW' }), 'Something went wrong');
});
