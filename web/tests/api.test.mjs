// Test of src/lib/api.js: a write refused because of an outdated CSRF token is sent once more with the new one,
// and only a request nobody asked for is marked as one.
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';

let counter = 0;
const fresh = () => import(`../src/lib/api.js?case=${counter++}`); // module state is per case

let calls;
let answers; // path -> function (call) => [status, body]
beforeEach(() => {
  calls = [];
  answers = {};
  globalThis.fetch = async (path, { method, headers }) => {
    const call = { path, method, token: headers['X-CSRF-Token'] ?? '', background: headers['X-Background'] ?? '' };
    calls.push(call);
    const [status, body] = answers[path](call);
    return { ok: status < 400, status, json: async () => body };
  };
});
afterEach(() => { delete globalThis.fetch; });

const write = (api) => api('/api/focus', { method: 'POST', body: {} });
const onlyNew = (call) => (call.token === 'new' ? [200, { ok: true }] : [403, { error: 'forbidden' }]);
const sessionOf = (user) => () => [200, { authenticated: true, user, role: 'owner', csrf: 'new' }];

test('after a new sign-in of the same person in another tab the write goes through', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': onlyNew, '/api/session': sessionOf('mia') };
  assert.deepEqual(await write(api), { ok: true });
  assert.deepEqual(calls.map((c) => [c.path, c.token]), [['/api/focus', 'old'], ['/api/session', ''], ['/api/focus', 'new']]);
  await write(api);
  assert.equal(calls.at(-1).token, 'new'); // kept for the next one
  assert.equal(calls.length, 4);
});

test('several refused writes ask for the session only once', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': onlyNew, '/api/session': sessionOf('mia') };
  await Promise.all([write(api), write(api), write(api)]);
  assert.equal(calls.filter((c) => c.path === '/api/session').length, 1);
});

test('the session of another person is never used for the write', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': onlyNew, '/api/session': sessionOf('ben') };
  await assert.rejects(write(api), (e) => e.status === 403);
  assert.equal(calls.filter((c) => c.path === '/api/focus').length, 1);
});

test('a write under way is not repeated for a person who signed in here meanwhile', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': (call) => { setCsrf('new', 'ben'); return onlyNew(call); }, '/api/session': sessionOf('ben') };
  await assert.rejects(write(api), (e) => e.status === 403);
  assert.deepEqual(calls.map((c) => c.token), ['old']);
});

test('a refusal for the role stays one, without a second try', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('new', 'mia');
  answers = { '/api/focus': () => [403, { error: 'forbidden' }], '/api/session': sessionOf('mia') };
  await assert.rejects(write(api), (e) => e.status === 403);
  assert.equal(calls.filter((c) => c.path === '/api/focus').length, 1);
});

test('a session that is over is reported as signed out', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': onlyNew, '/api/session': () => [200, { authenticated: false }] };
  await assert.rejects(write(api), (e) => e.status === 401);
});

test('a write that asks for a fresh code is not sent again', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': () => [403, { error: 'confirm required' }] };
  await assert.rejects(write(api), (e) => e.body.error === 'confirm required');
  assert.equal(calls.length, 1);
});

test('only an automatic read is marked as background', async () => {
  const { api } = await fresh();
  answers = { '/api/system': () => [200, {}] };
  await api('/api/system');
  await api('/api/system', { background: false });
  await api('/api/system', { background: true });
  assert.deepEqual(calls.map((c) => c.background), ['', '', '1']);
});

test('a write is something a person does: never marked, not even by mistake', async () => {
  const { api, setCsrf } = await fresh();
  setCsrf('old', 'mia');
  answers = { '/api/focus': onlyNew, '/api/session': sessionOf('mia') };
  await api('/api/focus', { method: 'POST', body: {}, background: true });
  assert.deepEqual(calls.map((c) => [c.path, c.background]), [['/api/focus', ''], ['/api/session', ''], ['/api/focus', '']]);
});

test('an automatic read that finds the session over says so like any other', async () => {
  const { api } = await fresh();
  answers = { '/api/system': () => [401, { error: 'unauthorized' }] };
  await assert.rejects(api('/api/system', { background: true }), (e) => e.status === 401);
});
