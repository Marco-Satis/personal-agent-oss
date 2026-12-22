// Test of src/lib/session.svelte.js: what counts as signed out, and what only as "no answer".
import { test, beforeEach, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';
import { listen } from '../src/lib/live.js';

let counter = 0;
let answer; // [status, body], or null when the server does not answer
let stream;
class FakeEventSource {
  static CLOSED = 2;
  constructor() { this.readyState = 0; stream = this; }
  addEventListener() {}
  close() { this.readyState = 2; }
}

beforeEach(() => {
  globalThis.$state = (value) => value; // plain object instead of the compiler's rune
  globalThis.EventSource = FakeEventSource;
  globalThis.fetch = async () => {
    if (!answer) throw new TypeError('offline');
    const [status, body] = answer;
    return { ok: status < 400, status, json: async () => body };
  };
  mock.timers.enable({ apis: ['setTimeout'] });
});
afterEach(() => {
  mock.timers.reset();
  delete globalThis.$state;
  delete globalThis.EventSource;
  delete globalThis.fetch;
});
const fresh = () => import(`../src/lib/session.svelte.js?case=${counter++}`);
const signedInAs = (user) => [200, { authenticated: true, user, role: 'owner', csrf: 't' }];

async function streamEnds() {
  const stop = listen(['reset'], () => {});
  stream.readyState = 2;
  stream.onerror();
  await new Promise((resolve) => setImmediate(resolve));
  stop();
  mock.timers.tick(60000);
}

test('no answer at the start is an error to try again, not a sign-out', async () => {
  const { session, load } = await fresh();
  answer = null;
  await load();
  assert.equal(session.state, 'error');
  answer = [503, { error: 'busy' }];
  await load();
  assert.equal(session.state, 'error');
  answer = signedInAs('mia');
  await load();
  assert.equal(session.state, 'in');
});

test('a session that is over leads to the sign-in', async () => {
  const { session, load } = await fresh();
  answer = [200, { authenticated: false }];
  await load();
  assert.equal(session.state, 'out');
  assert.equal(session.before, false);
  answer = [401, { error: 'unauthorized' }];
  await load();
  assert.equal(session.state, 'out');
});

test('when the live stream ends the session is asked, and an ended one closes the open screen', async () => {
  const { session, load } = await fresh();
  answer = signedInAs('mia');
  await load();
  await streamEnds();
  assert.equal(session.state, 'in'); // only the stream was refused
  answer = null;
  await streamEnds();
  assert.equal(session.state, 'in'); // no answer proves nothing
  answer = [200, { authenticated: false }];
  await streamEnds();
  assert.equal(session.state, 'out');
  assert.equal(session.user, '');
  assert.equal(session.before, true);
});
