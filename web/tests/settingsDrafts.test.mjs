// Test of src/lib/settingsDrafts.js: a reload never throws away what is typed and not saved.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mergeDrafts, savedText, withSaved } from '../src/lib/settingsDrafts.js';

const data = (values, revision = 'r1') => ({ revision, groups: [{ id: 'g', keys: Object.entries(values).map(([key, value]) => ({ key, value })) }] });

test('saving one group keeps the unsaved fields of the others', () => {
  const before = data({ A: '1', B: '2', C: '3' });
  const next = data({ A: '10', B: '2', C: '33' });
  assert.deepEqual(mergeDrafts(before, { A: '10', B: 'typed', C: '3' }, next, ['A']), { A: '10', B: 'typed', C: '33' });
});

test('a saved field takes the value of the server, a new field too', () => {
  const next = data({ A: 'normal', D: '4' });
  assert.deepEqual(mergeDrafts(data({ A: '1' }), { A: ' normal ' }, next, ['A']), { A: 'normal', D: '4' });
});

test('the first load takes the values of the server', () => {
  assert.deepEqual(mergeDrafts(null, {}, data({ A: '1', B: null })), { A: '1', B: '' });
});

test('when the reload after a save fails the saved values and the new revision stand', () => {
  const now = withSaved(data({ A: '1', B: '2' }), { A: '10', B: null }, 'r2');
  assert.equal(now.revision, 'r2');
  assert.deepEqual(now.groups[0].keys.map((k) => k.value), ['10', '']);
});

test('the message after a save promises only what the server says', () => {
  assert.equal(savedText({ applies_now: ['A'] }, ['A']), 'Gespeichert. Es gilt sofort.');
  assert.equal(savedText({ applies_now: [] }, ['B']), 'Gespeichert. Es gilt ab dem nächsten Start des Assistenten.');
  assert.match(savedText({ applies_now: ['A'] }, ['A', 'B']), /Ein Teil gilt sofort/);
  assert.match(savedText({}, ['A']), /Manche Änderungen gelten sofort/);
});
