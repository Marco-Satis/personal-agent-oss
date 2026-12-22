// Helpers of the file area. Names, labels and content that come from the server are data: they are shown as text
// only (never as markup), never put into a log line or an error text, and never stored in the browser.
import { api, ApiError, explain, withToken } from './api.js';

// What the server may show inline (D2): safe raster images only. Everything else is a download.
const IMAGE = /\.(png|jpe?g|gif|webp)$/i;
const TEXT = /\.(txt|md|csv|log|json|yaml|yml|ini|conf)$/i;

export const MAX_UPLOAD_BYTES = 25 * 1024 * 1024; // the server's limit per file (D4, fileupload.MAX_UPLOAD_BYTES; a test pins both)
export const MAX_THUMB_BYTES = 300 * 1024; // a grid tile loads the image itself only up to this size
export const MAX_TEXT_BYTES = 256 * 1024; // the text preview shows at most this much (design 4.5)

export const isImage = (name) => IMAGE.test(String(name || ''));
export const isText = (name) => TEXT.test(String(name || ''));

export function sizeText(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '';
  if (n < 1024) return `${n} B`;
  const units = ['KB', 'MB', 'GB'];
  let value = n / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  return `${value >= 10 ? Math.round(value) : value.toFixed(1).replace('.', ',')} ${units[i]}`;
}

const dateOnly = new Intl.DateTimeFormat('de-DE', { day: 'numeric', month: 'short', year: 'numeric' });
export function dateText(epochSeconds) {
  return typeof epochSeconds === 'number' && Number.isFinite(epochSeconds) ? dateOnly.format(new Date(epochSeconds * 1000)) : '';
}

export function daysLeftText(days) {
  const n = Number(days);
  if (!Number.isFinite(n) || n <= 0) return 'läuft heute ab';
  return n === 1 ? 'noch 1 Tag' : `noch ${Math.ceil(n)} Tage`;
}

// One change of an entry: the version the person saw travels as If-Match, so a change made meanwhile is not overwritten.
export function change(id, action, etag, body) {
  return api(`/api/files/${encodeURIComponent(id)}/${action}`, {
    method: 'POST',
    body: body ?? {},
    headers: { 'If-Match': `"${etag}"` },
  });
}

export const undo = (seq) => api(`/api/files/journal/${encodeURIComponent(seq)}/undo`, { method: 'POST', body: {} });
export const restoreFromTrash = (nr, body) => api(`/api/files/trash/${encodeURIComponent(nr)}/restore`, { method: 'POST', body: body ?? {} });

// What the person reads for a failed file call. The server's own text is never passed through, and no name is in it.
export function problem(e) {
  if (!(e instanceof ApiError)) return explain(e);
  const reason = String(e.body.error || '');
  switch (e.status) {
    case 400: return 'Dieser Name oder diese Eingabe ist nicht erlaubt. Namen dürfen nicht leer sein und weder „/“ noch Steuerzeichen enthalten.';
    case 403: return 'Das ist für deine Rolle nicht vorgesehen.';
    case 404: return 'Das gibt es nicht mehr. Die Ansicht wird neu geladen.';
    case 409:
      if (reason === 'name taken') return 'Dieser Name ist an der Stelle schon vergeben.';
      if (reason === 'cannot be undone') return 'Das lässt sich nicht mehr rückgängig machen, weil sich danach etwas geändert hat.';
      if (reason === 'origin folder missing') return 'Den alten Ordner gibt es nicht mehr. Wähle einen anderen.';
      if (reason === 'too many files') return `Das sind mehr als ${Number(e.body.limit) || 20} Dateien. Zum Löschen musst du die genaue Zahl bestätigen.`;
      if (reason === 'the file root is not available') return 'Der Dateibereich ist gerade nicht erreichbar.';
      return 'Der Ordner hat sich geändert. Die Ansicht wird neu geladen.';
    case 412: return 'Die Datei wurde inzwischen geändert. Die Ansicht wird neu geladen, dann versuche es noch einmal.';
    case 413: return `Die Datei ist zu groß. Erlaubt sind höchstens ${sizeText(Number(e.body.max_bytes) || MAX_UPLOAD_BYTES)}.`;
    case 415: return 'Der Inhalt passt nicht zur Endung der Datei, darum wurde sie nicht angenommen.';
    case 428: return 'Die Ansicht ist nicht aktuell. Sie wird neu geladen.';
    case 507: return 'Der Dateibereich ist voll.';
    default: return explain(e);
  }
}

// The suggestion of a name conflict is a name from the server: it is only ever put into an input, never into markup.
export const suggestion = (e) => (e instanceof ApiError && e.status === 409 && typeof e.body.suggestion === 'string' ? e.body.suggestion : '');

// Upload as one raw PUT stream (D4): progress and abort need XMLHttpRequest. The file name travels percent-encoded
// in the query; the CSRF token of the session in its header. Resolves with the parsed answer, rejects with ApiError.
export const upload = (folderId, file, options = {}) => withToken((token) => put(folderId, file, token, options));

function put(folderId, file, token, { onprogress, signal }) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', `/api/files/folders/${encodeURIComponent(folderId)}/upload?name=${encodeURIComponent(file.name)}`);
    xhr.withCredentials = false; // same origin: the cookie goes along anyway
    xhr.setRequestHeader('Accept', 'application/json');
    if (token) xhr.setRequestHeader('X-CSRF-Token', token);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onprogress?.(event.loaded / event.total);
    };
    xhr.onerror = () => reject(new ApiError(0, {}));
    xhr.onabort = () => reject(new DOMException('aborted', 'AbortError'));
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { data = null; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new ApiError(xhr.status, data));
    };
    if (signal) {
      if (signal.aborted) { reject(new DOMException('aborted', 'AbortError')); return; }
      signal.addEventListener('abort', () => xhr.abort(), { once: true });
    }
    xhr.send(file);
  });
}

// How long an upload has to pause before the next try: seconds after a rate limit, 0 for every other failure.
export function pauseSeconds(e) {
  if (!(e instanceof ApiError) || e.status !== 429) return 0;
  const wait = Number(e.body.retry_after);
  return Number.isFinite(wait) && wait > 0 ? Math.ceil(wait) : 5;
}

// Waits, and rejects like an aborted upload when the person cancels meanwhile.
export function pause(seconds, signal) {
  return new Promise((resolve, reject) => {
    const stop = () => { clearTimeout(timer); reject(new DOMException('aborted', 'AbortError')); };
    const timer = setTimeout(() => { signal?.removeEventListener('abort', stop); resolve(); }, seconds * 1000);
    if (signal?.aborted) stop();
    else signal?.addEventListener('abort', stop, { once: true });
  });
}

// Where the page after this one starts, or null when it was the last. An offset that does not lead further counts as
// the end: it would bring the same page again and again.
export const nextPage = (offset, page) => (page.next_offset > offset ? page.next_offset : null);

// Loads a folder again as far as it was loaded before: `get(offset)` answers one page {entries, next_offset, ...}. Without
// this a refresh would cut a long list back to its first page.
export async function samePages(get, loaded) {
  const page = await get(0);
  const entries = [...(page.entries || [])];
  const seen = new Set(entries.map((e) => e.id));
  let next = nextPage(0, page);
  while (entries.length < loaded && next !== null) {
    const more = await get(next);
    for (const e of more.entries || []) {
      if (!seen.has(e.id)) { seen.add(e.id); entries.push(e); }
    }
    next = nextPage(next, more);
  }
  return { ...page, entries, next_offset: next };
}

// The text preview: the download route (no Range: the server has no ranges), plain text only, never markup.
// The caller only asks for files up to MAX_TEXT_BYTES; a longer body is cut anyway.
export async function textPreview(id) {
  let response;
  try {
    response = await fetch(`/api/files/${encodeURIComponent(id)}/download`, { credentials: 'same-origin' });
  } catch {
    throw new ApiError(0, {});
  }
  if (!response.ok) throw new ApiError(response.status, null);
  const buffer = await response.arrayBuffer();
  const cut = buffer.byteLength > MAX_TEXT_BYTES;
  return { text: new TextDecoder('utf-8', { fatal: false }).decode(cut ? buffer.slice(0, MAX_TEXT_BYTES) : buffer), cut };
}
