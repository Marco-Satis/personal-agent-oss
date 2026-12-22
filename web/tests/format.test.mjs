// Test of src/lib/format.js: the time left of an approval runs down while it is on the screen.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { expiryText, secondsLeft } from '../src/lib/format.js';

test('the time left counts from the moment the data was loaded', () => {
  assert.equal(secondsLeft(300, 1000, 1000), 300);
  assert.equal(secondsLeft(300, 1000, 121000), 180);
  assert.equal(secondsLeft(300, 1000, 999000), 0);
  assert.equal(secondsLeft(300, 5000, 1000), 300); // a clock set back never adds time
  assert.equal(secondsLeft(undefined, 0, 0), 0);
});

test('the text says when it is over', () => {
  assert.equal(expiryText(180), 'läuft in 3 min ab');
  assert.equal(expiryText(0), 'ist abgelaufen');
});
