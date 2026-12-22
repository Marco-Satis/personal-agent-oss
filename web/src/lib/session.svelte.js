import { api, ApiError, setCsrf } from './api.js';
import { setLostHandler } from './live.js';

// Who is signed in. `state` is 'loading' until the first answer of /api/session, 'error' if there was none.
// `before`: somebody was signed in since the page was opened, so the sign-in screen replaces another one.
export const session = $state({ state: 'loading', user: '', role: '', before: false });

function apply(data) {
  if (data && data.authenticated) {
    session.user = String(data.user || '');
    setCsrf(data.csrf, session.user);
    session.role = String(data.role || '');
    session.state = 'in';
    session.before = true;
  } else {
    setCsrf('');
    session.user = '';
    session.role = '';
    session.state = 'out';
  }
}

export async function load() {
  session.state = 'loading';
  try {
    apply(await api('/api/session'));
  } catch (e) {
    // No answer is not "signed out": the cookie may still be good, so the person can try again.
    if (e instanceof ApiError && e.status === 401) apply(null);
    else session.state = 'error';
  }
}

// The live stream ended for good. That happens at the limit of streams, but also when the session ran out or was
// ended elsewhere: then the open screen must not stay visible. A new sign-in in another tab brings its token along.
async function check() {
  if (session.state !== 'in') return;
  let data;
  try {
    data = await api('/api/session', { background: true });
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 401)) return; // no answer: the stream tries again and asks again
  }
  if (session.state === 'in') apply(data);
}
setLostHandler(check);

export function signedIn(data) {
  apply(data);
}

export function signedOut() {
  apply(null);
}

export async function logout() {
  try {
    await api('/api/logout', { method: 'POST', body: {} });
  } catch {
    // the cookie may be gone already: the screen goes to sign-in either way
  }
  signedOut();
}
