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

export function minutes(seconds) {
  return Math.max(1, Math.ceil((Number(seconds) || 0) / 60));
}
