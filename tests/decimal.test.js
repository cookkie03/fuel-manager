const test = require('node:test');
const assert = require('node:assert');
const { parseDecimal } = require('../decimal.js');

test('accepts comma and dot', () => {
  for (const text of ['6,7', '6.7', ' 6,7 ']) assert.strictEqual(parseDecimal(text), 6.7);
  assert.strictEqual(parseDecimal('12'), 12);
  assert.strictEqual(parseDecimal(',5'), 0.5);
  assert.strictEqual(parseDecimal('6,'), 6);
  assert.strictEqual(parseDecimal('1,789', 3), 1.789);
  assert.strictEqual(parseDecimal(6.7), 6.7);
});

test('rejects instead of truncating', () => {
  const bad = ['', ' ', ',', 'abc', '6,7,8', '6.7.8', '1.234,56', '1,234.56', '1.000', '1,000',
    '6,7 km', '-3', '1e3', '1 000', null, undefined, NaN, Infinity];
  for (const value of bad) assert.ok(Number.isNaN(parseDecimal(value)), String(value));
  assert.ok(Number.isNaN(parseDecimal('1,7891', 3)));
});
