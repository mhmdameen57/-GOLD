import assert from 'node:assert/strict';
import { test } from 'node:test';

import { Store } from '../../assets/js/core/store.js';

test('set notifies key subscribers with value and previous value', () => {
  const s = new Store({ a: 1 });
  const calls = [];
  s.subscribe('a', (v, prev) => calls.push([v, prev]));
  s.set('a', 2);
  assert.deepEqual(calls, [[2, 1]]);
  assert.equal(s.get('a'), 2);
});

test('setting the same value does not notify', () => {
  const s = new Store({ a: 1 });
  let count = 0;
  s.subscribe('a', () => count++);
  s.set('a', 1);
  assert.equal(count, 0);
});

test('immediate subscription runs once with the current value', () => {
  const s = new Store({ a: 'x' });
  const seen = [];
  s.subscribe('a', (v) => seen.push(v), { immediate: true });
  assert.deepEqual(seen, ['x']);
});

test('unsubscribe stops notifications; other keys are isolated', () => {
  const s = new Store({ a: 1, b: 1 });
  let a = 0;
  const off = s.subscribe('a', () => a++);
  s.set('b', 2);
  assert.equal(a, 0);
  off();
  s.set('a', 5);
  assert.equal(a, 0);
});

test('patch shallow-merges objects', () => {
  const s = new Store({ ks: { active: false, by: 'x' } });
  s.patch('ks', { active: true });
  assert.deepEqual(s.get('ks'), { active: true, by: 'x' });
});
