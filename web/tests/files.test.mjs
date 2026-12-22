// Test of src/lib/files.js: reload as far as before, the pause after a rate limit, the texts.
import { test, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';
import { ApiError } from '../src/lib/api.js';
import { nextPage, pause, pauseSeconds, problem, samePages } from '../src/lib/files.js';

afterEach(() => mock.timers.reset());

const all = Array.from({ length: 430 }, (_, i) => ({ id: `e${i}` }));
function folder(asked, rows = all) {
  return async (offset) => {
    asked.push(offset);
    const next = offset + 200;
    return { root: { id: 'r' }, entries: rows.slice(offset, next), total: rows.length, next_offset: next < rows.length ? next : null };
  };
}

test('a new view loads one page', async () => {
  const asked = [];
  const page = await samePages(folder(asked), 0);
  assert.deepEqual(asked, [0]);
  assert.equal(page.entries.length, 200);
  assert.equal(page.next_offset, 200);
});

test('a refresh keeps the rows that "load more" had added', async () => {
  const asked = [];
  const page = await samePages(folder(asked), 400);
  assert.deepEqual(asked, [0, 200]);
  assert.equal(page.entries.length, 400);
  assert.equal(page.next_offset, 400);
  assert.equal(page.total, 430);
  assert.equal(page.root.id, 'r');
});

test('a folder that got shorter ends the refresh, and no row comes twice', async () => {
  const asked = [];
  const short = await samePages(folder(asked, all.slice(0, 210)), 400);
  assert.equal(short.entries.length, 210);
  assert.equal(short.next_offset, null);
  const moved = await samePages(async (offset) => (offset
    ? { entries: [{ id: 'b' }, { id: 'c' }], total: 3, next_offset: null }
    : { entries: [{ id: 'a' }, { id: 'b' }], total: 3, next_offset: 2 }), 3);
  assert.deepEqual(moved.entries.map((e) => e.id), ['a', 'b', 'c']);
});

test('a next page that does not lead further ends the refresh', async () => {
  for (const [stuck, calls] of [[0, 1], [200, 2]]) { // the first page points at itself, or the second one does
    const asked = [];
    const page = await samePages(async (offset) => {
      asked.push(offset);
      if (asked.length > 5) throw new Error('asked again and again');
      return { entries: [{ id: `e${offset}` }], total: 430, next_offset: stuck };
    }, 400);
    assert.equal(asked.length, calls);
    assert.equal(page.next_offset, null);
  }
});

test('"load more" goes on only to a later page', () => {
  assert.equal(nextPage(200, { next_offset: 400 }), 400);
  for (const next_offset of [200, 0, null, undefined]) assert.equal(nextPage(200, { next_offset }), null);
});

test('only a rate limit makes an upload wait, as long as the server says', () => {
  assert.equal(pauseSeconds(new ApiError(429, { error: 'rate limited', retry_after: 12.2 })), 13);
  assert.equal(pauseSeconds(new ApiError(429, {})), 5);
  assert.equal(pauseSeconds(new ApiError(507, { retry_after: 9 })), 0);
  assert.equal(pauseSeconds(new Error('x')), 0);
});

test('the pause ends after its time or with the cancel button', async () => {
  mock.timers.enable({ apis: ['setTimeout'] });
  let over = false;
  const waiting = pause(3).then(() => { over = true; });
  mock.timers.tick(2999);
  await Promise.resolve();
  assert.equal(over, false);
  mock.timers.tick(1);
  await waiting;
  assert.equal(over, true);

  const stop = new AbortController();
  const cancelled = pause(3, stop.signal);
  stop.abort();
  await assert.rejects(cancelled, { name: 'AbortError' });
  await assert.rejects(pause(3, stop.signal), { name: 'AbortError' });
});

test('the texts name the real reason', () => {
  assert.match(problem(new ApiError(400, {})), /weder „\/“ noch Steuerzeichen/);
  assert.match(problem(new ApiError(409, { error: 'origin folder missing' })), /^Den alten Ordner gibt es nicht mehr/);
});
