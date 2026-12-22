// Dates and spans in German, for people (the server sends epoch seconds and plain numbers).
const day = new Intl.DateTimeFormat('de-DE', { weekday: 'short', day: 'numeric', month: 'short' });
const clock = new Intl.DateTimeFormat('de-DE', { hour: '2-digit', minute: '2-digit' });

export function when(epochSeconds, now = new Date()) {
  if (typeof epochSeconds !== 'number') return '';
  const d = new Date(epochSeconds * 1000);
  const same = (a, b) => a.toDateString() === b.toDateString();
  const yesterday = new Date(now.getTime() - 86400000);
  const time = clock.format(d);
  if (same(d, now)) return `heute ${time}`;
  if (same(d, yesterday)) return `gestern ${time}`;
  return `${day.format(d)}, ${time}`;
}

// Seconds left of a span the server named when the data was loaded (both times in ms): it runs down while it is shown.
export function secondsLeft(seconds, loadedAt, now) {
  return Math.max(0, (Number(seconds) || 0) - Math.max(0, now - loadedAt) / 1000);
}

export const EXPIRY_TICK_MS = 15000; // how often a screen counts the time left of an approval down

export function expiryText(seconds) {
  return seconds > 0 ? `läuft in ${minutes(seconds)} min ab` : 'ist abgelaufen';
}

export function minutes(seconds) {
  return Math.max(1, Math.ceil((Number(seconds) || 0) / 60));
}
