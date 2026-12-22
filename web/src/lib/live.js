// Server-sent events of the app: the server sends ids and fixed words only (never text), so a screen reacts by
// loading again. All screens share ONE stream (the server allows only a few per person), and it connects
// again by itself: an answer other than 200 (for example 503 at the limit) ends an EventSource for good,
// so the stream is opened anew after a pause. `state` is 'connecting' | 'on' | 'off'.
const RETRY_MS = [2000, 5000, 10000, 30000];
const GRACE_MS = 3000; // a screen change closes one listener and opens the next: keep the stream meanwhile

const subs = new Set();
let source = null;
let attached = new Set(); // kinds with a listener on the current source
let state = 'connecting';
let lost = false; // the stream was gone for good since the last time it was on
let failures = 0;
let retryTimer = null;
let closeTimer = null;
let onLost = null; // called each time the server ends the stream for good: the session may be over

export function setLostHandler(fn) {
  onLost = fn;
}

function setState(next) {
  state = next;
  for (const sub of [...subs]) sub.onState?.(next);
}

function dispatch(kind) {
  for (const sub of [...subs]) {
    if (!sub.kinds.has(kind)) continue;
    try { sub.onEvent(kind); } catch { /* one screen must not stop the others */ }
  }
}

function attach(kind) {
  if (!source || attached.has(kind)) return;
  attached.add(kind);
  source.addEventListener(kind, () => dispatch(kind));
}

function open() {
  clearTimeout(retryTimer);
  retryTimer = null;
  if (state !== 'connecting') setState('connecting');
  const own = new EventSource('/api/events');
  source = own;
  attached = new Set();
  own.onopen = () => {
    if (source !== own) return;
    failures = 0;
    const missed = lost;
    lost = false;
    setState('on');
    // A new stream sends no Last-Event-ID, so after a loss every screen loads again.
    if (missed) dispatch('reset');
  };
  own.onerror = () => {
    if (source !== own) return;
    if (own.readyState !== EventSource.CLOSED) { setState('connecting'); return; } // the browser tries again itself
    own.close();
    source = null;
    attached = new Set();
    lost = true;
    setState('off');
    // Nobody listens any more (last screen left during the pause): no new stream for nobody.
    retryTimer = setTimeout(() => { retryTimer = null; if (subs.size > 0) open(); }, RETRY_MS[Math.min(failures, RETRY_MS.length - 1)]);
    failures += 1;
    onLost?.();
  };
  for (const sub of subs) for (const kind of sub.kinds) attach(kind);
}

function shutdown() {
  closeTimer = null;
  clearTimeout(retryTimer);
  retryTimer = null;
  source?.close();
  source = null;
  attached = new Set();
  state = 'connecting';
  lost = false;
  failures = 0;
}

// Returns a function that stops listening; the stream closes a moment after the last listener left.
export function listen(kinds, onEvent, onState) {
  const sub = { kinds: new Set(kinds), onEvent, onState };
  subs.add(sub);
  clearTimeout(closeTimer);
  closeTimer = null;
  if (!source) open(); // also ends a waiting pause: a new screen is a good moment to try again
  else for (const kind of sub.kinds) attach(kind);
  onState?.(state);
  return () => {
    subs.delete(sub);
    if (subs.size === 0) closeTimer = setTimeout(shutdown, GRACE_MS);
  };
}
