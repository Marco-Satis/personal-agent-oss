// The one place that talks to the server. Same origin only, JSON only, the CSRF token of the session on every
// change. Anything that comes back is data: it is shown as text, never as markup.
let csrf = '';

export function setCsrf(token) {
  csrf = typeof token === 'string' ? token : '';
}

export class ApiError extends Error {
  constructor(status, body) {
    super(`HTTP ${status}`);
    this.status = status;
    this.body = body && typeof body === 'object' ? body : {};
  }
}

// The CSRF token for a request this module does not send itself (the raw upload stream of the file area).
export function csrfToken() {
  return csrf;
}

// `headers`: extra request headers a write may need (the file area names the version it saw with If-Match).
export async function api(path, { method = 'GET', body, headers: extra } = {}) {
  const headers = { Accept: 'application/json', ...(extra || {}) };
  if (method !== 'GET') {
    headers['Content-Type'] = 'application/json';
    if (csrf) headers['X-CSRF-Token'] = csrf;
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
