// The one place that talks to the server. Same origin only, JSON only, the CSRF token of the session on every
// change. Anything that comes back is data: it is shown as text, never as markup.
let csrf = '';
let owner = ''; // whose session the token belongs to: a renewed token is taken only for the same person

export function setCsrf(token, user = '') {
  csrf = typeof token === 'string' ? token : '';
  owner = csrf ? String(user || '') : '';
}

export class ApiError extends Error {
  constructor(status, body) {
    super(`HTTP ${status}`);
    this.status = status;
    this.body = body && typeof body === 'object' ? body : {};
  }
}

// A new sign-in in another tab replaces the session cookie, and with it the CSRF token this tab still holds: every
// write is then refused with 403 `forbidden`, the same answer a role gets. So the session is asked once. True means
// there is a newer token of the SAME person and the write may be sent again; a session that is over counts as 401.
let renewing = null;
async function newerToken(sent, user) {
  if (!user || owner !== user) return false; // nobody was signed in, or somebody else has signed in here meanwhile
  if (csrf !== sent) return true; // another request has fetched it already
  renewing ??= send('/api/session', {}).finally(() => { renewing = null; });
  let data;
  try { data = await renewing; } catch { return false; } // the refusal itself is the better answer
  if (!data) return false;
  if (!data.authenticated) throw new ApiError(401, { error: 'unauthorized' });
  if (String(data.user || '') !== user || owner !== user) return false;
  if (csrf === sent) setCsrf(data.csrf, user);
  return csrf !== sent;
}

// Sends a write with the current token, and a second time only if the refusal came from an outdated token.
export async function withToken(write) {
  const sent = csrf;
  const user = owner;
  try {
    return await write(sent);
  } catch (e) {
    const refused = e instanceof ApiError && e.status === 403 && e.body.error === 'forbidden';
    if (!refused || !(await newerToken(sent, user))) throw e;
    return write(csrf);
  }
}

// `headers`: extra request headers a write may need (the file area names the version it saw with If-Match).
// `background`: a GET nobody asked for (a timer, a live event). The server is told so, because an open tab that keeps
// itself fresh is no sign that the person is still there. The first load of a screen and every click leave it out.
export function api(path, options = {}) {
  if ((options.method || 'GET') === 'GET') return send(path, options);
  return withToken((token) => send(path, options, token));
}

async function send(path, { method = 'GET', body, headers: extra, background = false } = {}, token = '') {
  const headers = { Accept: 'application/json', ...(extra || {}) };
  if (background && method === 'GET') headers['X-Background'] = '1';
  if (method !== 'GET') {
    headers['Content-Type'] = 'application/json';
    if (token) headers['X-CSRF-Token'] = token;
  }
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, {});
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) throw new ApiError(response.status, data);
  return data;
}

// What the person reads for a failed call; the server's own text is never passed through.
export function explain(error) {
  if (!(error instanceof ApiError)) return 'Etwas ist schiefgelaufen. Bitte versuche es noch einmal.';
  const wait = Number(error.body.retry_after);
  switch (error.status) {
    case 0: return 'Der Server ist gerade nicht erreichbar. Prüfe die Verbindung und versuche es noch einmal.';
    case 401: return 'Das hat nicht geklappt. Prüfe deine Eingaben und versuche es noch einmal.';
    case 429: if (error.body.error === 'rate limited') {
      return Number.isFinite(wait) && wait > 0
        ? `Zu viele Änderungen kurz hintereinander. Bitte warte ${Math.ceil(wait)} Sekunden.`
        : 'Zu viele Änderungen kurz hintereinander. Bitte warte kurz.';
    }
      return Number.isFinite(wait) && wait > 0
      ? `Zu viele Versuche. Bitte warte ${wait < 90 ? `${Math.ceil(wait)} Sekunden` : `${Math.ceil(wait / 60)} Minuten`}.`
      : 'Zu viele Versuche. Bitte warte kurz.';
    case 423: return 'Heute wurden zu viele falsche Codes eingegeben, darum ist die Code-Eingabe gesperrt. Melde dich neu mit einem Passkey oder einem Wiederherstellungscode an. Sonst endet die Sperre nach 24 Stunden von selbst.';
    case 503: return 'Der Server ist gerade ausgelastet. Versuche es in ein paar Sekunden noch einmal.';
    default: return 'Etwas ist schiefgelaufen. Bitte versuche es noch einmal.';
  }
}
