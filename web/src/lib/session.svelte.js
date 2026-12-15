import { api, setCsrf } from './api.js';

// Who is signed in. `state` is 'loading' until the first answer of /api/session.
export const session = $state({ state: 'loading', user: '', role: '' });

function apply(data) {
  if (data && data.authenticated) {
    setCsrf(data.csrf);
    session.user = String(data.user || '');
    session.role = String(data.role || '');
    session.state = 'in';
  } else {
    setCsrf('');
    session.user = '';
    session.role = '';
    session.state = 'out';
  }
}

export async function load() {
  try {
    apply(await api('/api/session'));
  } catch {
    apply(null);
  }
}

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
