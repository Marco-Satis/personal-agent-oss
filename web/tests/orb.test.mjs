// Test of src/lib/orb.js without a browser: when the sphere draws again, when it stands still, and that a change of
// state takes the same time at any frame rate. The state of a frame is read from the ring that only `listen` has.
import { test, beforeEach, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';

const RING = 0.45; // opacity of the full ring in draw()
let counter = 0;
let frames; // callbacks waiting for the next animation frame
let queries;
let time;

beforeEach(() => {
  frames = [];
  queries = {};
  time = 1000;
  mock.method(performance, 'now', () => time);
  const target = () => ({ addEventListener() {} });
  globalThis.matchMedia = (q) => (queries[q] ??= { matches: false, ...target() });
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#406080' });
  globalThis.requestAnimationFrame = (cb) => frames.push(cb);
  globalThis.addEventListener = () => {};
  globalThis.document = { hidden: false, documentElement: {}, ...target(), createElement: () => canvas() };
});
afterEach(() => {
  mock.restoreAll();
  for (const name of ['matchMedia', 'getComputedStyle', 'requestAnimationFrame', 'addEventListener', 'document']) delete globalThis[name];
});

const fresh = () => import(`../src/lib/orb.js?case=${counter++}`); // module state is per case

let drawn; // the canvas created last: { count, ring }
function canvas() {
  const seen = { count: 0, ring: 0 };
  drawn = seen;
  const ctx = {
    clearRect() { seen.count += 1; seen.ring = 0; },
    set strokeStyle(value) { seen.ring = Number(/([\d.e-]+)\)$/.exec(value)[1]); }, // small stages stroke only the ring
    createRadialGradient: () => ({ addColorStop() {} }),
    fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, arc() {}, stroke() {}, fill() {},
  };
  return { setAttribute() {}, remove() {}, getContext: () => ctx };
}
const element = () => ({ append() {}, offsetParent: {}, getBoundingClientRect: () => ({ width: 40, height: 40 }) });

function frame(ms = 0) {
  time += ms;
  const due = frames;
  frames = [];
  for (const cb of due) cb(time);
}

test('a stage at rest draws one picture and asks for no further frame', async () => {
  const { addStage } = await fresh();
  addStage(element(), { still: true });
  const seen = drawn;
  frame();
  assert.equal(seen.count, 1);
  assert.equal(frames.length, 0);
});

test('a stage at rest beside a moving one does not stop it', async () => {
  const { addStage } = await fresh();
  addStage(element(), { still: true });
  const remove = addStage(element());
  frame();
  assert.equal(frames.length, 1);
  remove();
  frame(16);
  assert.equal(frames.length, 0); // the moving stage is gone: the rest stands still again
});

test('standing still shows the new state at once, for each of the three reasons', async () => {
  const reasons = {
    stage: (orb) => orb.addStage(element(), { still: true }),
    paused: (orb) => { orb.addStage(element()); orb.setPaused(true); },
    'reduced motion': (orb) => { queries['(prefers-reduced-motion: reduce)'].matches = true; orb.addStage(element()); },
  };
  for (const [name, rest] of Object.entries(reasons)) {
    frames = [];
    const orb = await fresh();
    rest(orb);
    const seen = drawn;
    frame();
    assert.equal(seen.ring, 0, name);
    orb.setOrbState('listen');
    frame(16);
    assert.ok(Math.abs(seen.ring - RING) < 1e-9, `${name}: ${seen.ring}`);
    assert.equal(frames.length, 0, name);
    queries['(prefers-reduced-motion: reduce)'].matches = false;
  }
});

test('a change of state takes the same time at 20 and at 120 frames per second', async () => {
  const after = async (fps) => {
    frames = [];
    const { addStage, setOrbState } = await fresh();
    addStage(element());
    const seen = drawn;
    frame();
    setOrbState('listen');
    for (let n = 0; n < fps * 0.2; n += 1) frame(1000 / fps);
    return seen.ring;
  };
  const slow = await after(20);
  const fast = await after(120);
  assert.ok(slow > 0.5 * RING && slow < 0.95 * RING, `under way: ${slow}`);
  assert.ok(Math.abs(slow - fast) < 1e-6, `${slow} and ${fast}`);
});

test('after a pause the sphere goes on from where it stood', async () => {
  const { addStage, setPaused, isPaused } = await fresh();
  addStage(element());
  frame();
  setPaused(true);
  assert.equal(isPaused(), true);
  frame(16);
  assert.equal(frames.length, 0);
  setPaused(false);
  assert.equal(isPaused(), false);
  frame(60000);
  assert.equal(frames.length, 1);
});
