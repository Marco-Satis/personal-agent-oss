// Test of src/lib/live.js (C3-02): one shared stream, connects again after the server closed it for good.
// Run: node --test web/tests/   (tests/test_web_live_js.py runs it with pytest when node exists)
import { test, beforeEach, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';

class FakeEventSource {
  static CLOSED = 2;
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.closed = false;
    this.handlers = new Map();
    FakeEventSource.instances.push(this);
  }
  addEventListener(kind, fn) { this.handlers.set(kind, [...(this.handlers.get(kind) ?? []), fn]); }
  close() { this.closed = true; this.readyState = FakeEventSource.CLOSED; }
  // test helpers: what the browser does
  opened() { this.readyState = 1; this.onopen?.(); }
  emit(kind) { for (const fn of this.handlers.get(kind) ?? []) fn({}); }
  failForGood() { this.readyState = FakeEventSource.CLOSED; this.onerror?.(); } // e.g. the answer was 503
  failTemporarily() { this.readyState = 0; this.onerror?.(); } // the browser tries again itself
}

let counter = 0;
const fresh = () => import(`../src/lib/live.js?case=${counter++}`); // module state is per case

beforeEach(() => {
  FakeEventSource.instances = [];
  globalThis.EventSource = FakeEventSource;
  mock.timers.enable({ apis: ['setTimeout'] });
});
afterEach(() => {
  mock.timers.reset();
  delete globalThis.EventSource;
});

const last = () => FakeEventSource.instances.at(-1);

test('all screens share one stream and get only their own kinds', async () => {
  const { listen } = await fresh();
  const a = [];
  const b = [];
  listen(['approval.new', 'reset'], (k) => a.push(k));
  listen(['files.changed'], (k) => b.push(k));
  assert.equal(FakeEventSource.instances.length, 1);
  assert.equal(last().url, '/api/events');
  last().opened();
  last().emit('approval.new');
  last().emit('files.changed');
  last().emit('warning'); // nobody listens for it
  assert.deepEqual(a, ['approval.new']);
  assert.deepEqual(b, ['files.changed']);
});

test('a screen that joins later gets its kinds on the running stream', async () => {
  const { listen } = await fresh();
  listen(['approval.new'], () => {});
  last().opened();
  const late = [];
  listen(['files.changed'], (k) => late.push(k));
  assert.equal(FakeEventSource.instances.length, 1);
  last().emit('files.changed');
  assert.deepEqual(late, ['files.changed']);
});

test('the state callback gets the current state at once and every change', async () => {
  const { listen } = await fresh();
  const seen = [];
  listen(['reset'], () => {}, (s) => seen.push(s));
  assert.deepEqual(seen, ['connecting']);
  last().opened();
  assert.deepEqual(seen, ['connecting', 'on']);
  const joined = [];
  listen(['reset'], () => {}, (s) => joined.push(s));
  assert.deepEqual(joined, ['on']);
});

test('after a stream ended for good it connects again with a growing pause and the screens reload', async () => {
  const { listen } = await fresh();
  const events = [];
  const states = [];
  listen(['reset'], (k) => events.push(k), (s) => states.push(s));
  last().opened();
  assert.deepEqual(events, []); // the first connection is no reload

  last().failForGood();
  assert.equal(last().closed, true);
  assert.equal(states.at(-1), 'off');
  assert.equal(FakeEventSource.instances.length, 1);

  mock.timers.tick(1999);
  assert.equal(FakeEventSource.instances.length, 1); // 2 s pause not over yet
  mock.timers.tick(1);
  assert.equal(FakeEventSource.instances.length, 2);
  assert.equal(states.at(-1), 'connecting');
  last().opened();
  assert.equal(states.at(-1), 'on');
  assert.deepEqual(events, ['reset']); // a new stream knows no Last-Event-ID: load again
});

test('the pause between tries grows to 30 s and starts over after a success', async () => {
  const { listen } = await fresh();
  listen(['reset'], () => {});
  const pauses = [2000, 5000, 10000, 30000, 30000];
  for (const [i, pause] of pauses.entries()) {
    const before = FakeEventSource.instances.length;
    last().failForGood();
    mock.timers.tick(pause - 1);
    assert.equal(FakeEventSource.instances.length, before, `try ${i + 1}: too early`);
    mock.timers.tick(1);
    assert.equal(FakeEventSource.instances.length, before + 1, `try ${i + 1}: after ${pause} ms`);
  }
  last().opened();
  last().failForGood();
  mock.timers.tick(1999);
  assert.equal(FakeEventSource.instances.length, 6); // 1 first + 5 tries so far
  mock.timers.tick(1);
  assert.equal(FakeEventSource.instances.length, 7); // back to the short pause
});

test('a failure the browser repairs itself is no loss and opens no second stream', async () => {
  const { listen } = await fresh();
  const events = [];
  const states = [];
  listen(['reset'], (k) => events.push(k), (s) => states.push(s));
  last().opened();
  last().failTemporarily();
  assert.equal(states.at(-1), 'connecting');
  last().opened(); // the same EventSource connected again, replaying with Last-Event-ID
  assert.equal(states.at(-1), 'on');
  assert.equal(FakeEventSource.instances.length, 1);
  assert.deepEqual(events, []);
});

test('the stream closes a moment after the last screen left, not at once', async () => {
  const { listen } = await fresh();
  const stop = listen(['reset'], () => {});
  const first = last();
  first.opened();
  stop();
  assert.equal(first.closed, false);
  mock.timers.tick(2999);
  assert.equal(first.closed, false);
  mock.timers.tick(1);
  assert.equal(first.closed, true);
});

test('a screen change keeps the stream: the next screen joins within the grace time', async () => {
  const { listen } = await fresh();
  const stop = listen(['reset'], () => {});
  const first = last();
  first.opened();
  stop();
  mock.timers.tick(100);
  const got = [];
  listen(['approval.new'], (k) => got.push(k));
  mock.timers.tick(10000);
  assert.equal(FakeEventSource.instances.length, 1);
  assert.equal(first.closed, false);
  first.emit('approval.new');
  assert.deepEqual(got, ['approval.new']);
});

test('a screen that opens during the pause tries at once and leaves no second timer behind', async () => {
  const { listen } = await fresh();
  listen(['reset'], () => {});
  last().failForGood();
  assert.equal(FakeEventSource.instances.length, 1);
  listen(['approval.new'], () => {});
  assert.equal(FakeEventSource.instances.length, 2);
  mock.timers.tick(60000);
  assert.equal(FakeEventSource.instances.length, 2); // the old pause timer was cancelled
});

test('a listener that throws does not stop the other screens', async () => {
  const { listen } = await fresh();
  const ok = [];
  listen(['approval.new'], () => { throw new Error('boom'); });
  listen(['approval.new'], (k) => ok.push(k));
  last().opened();
  last().emit('approval.new');
  assert.deepEqual(ok, ['approval.new']);
});

test('a screen that left gets nothing more, also not the reload after a loss', async () => {
  const { listen } = await fresh();
  const gone = [];
  const stay = [];
  const stop = listen(['reset'], (k) => gone.push(k));
  listen(['reset'], (k) => stay.push(k));
  last().opened();
  stop();
  last().failForGood();
  mock.timers.tick(2000);
  last().opened();
  assert.deepEqual(gone, []);
  assert.deepEqual(stay, ['reset']);
});

test('after the grace time a new screen starts a clean stream', async () => {
  const { listen } = await fresh();
  const stop = listen(['reset'], () => {});
  last().opened();
  last().failForGood();
  stop();
  mock.timers.tick(3000); // closes, forgets the loss and the pause
  assert.equal(FakeEventSource.instances.length, 1); // the pause timer opened no stream for nobody
  const events = [];
  const states = [];
  listen(['reset'], (k) => events.push(k), (s) => states.push(s));
  assert.equal(FakeEventSource.instances.length, 2);
  assert.deepEqual(states, ['connecting']);
  last().opened();
  assert.deepEqual(events, []); // fresh start: the screen loads on its own, no extra reload
});

test('a stream that ended for good is reported once per try, a short interruption is not', async () => {
  const { listen, setLostHandler } = await fresh();
  let asked = 0;
  setLostHandler(() => { asked += 1; });
  listen(['reset'], () => {});
  last().opened();
  last().failTemporarily();
  assert.equal(asked, 0);
  last().failForGood();
  assert.equal(asked, 1);
  mock.timers.tick(2000);
  last().failForGood();
  assert.equal(asked, 2);
});
