// Service worker of the app (scope /app/): shows web push notices and nothing else. It caches nothing and
// intercepts no request. The notice is data: title and body are shown as plain text, never as markup.
// Payload: { title, ref } for a waiting approval, { title, body, ref } for a security notice.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

function text(value, fallback, max) {
  return typeof value === 'string' && value.trim() ? value.slice(0, max) : fallback;
}

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = {};
  }
  if (data === null || typeof data !== 'object') data = {};
  const title = text(data.title, 'Nightporch', 120);
  const options = { tag: text(data.ref, 'notice', 64), data: { url: '/app/' } };
  if (typeof data.body === 'string' && data.body.trim()) options.body = data.body.slice(0, 200);
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const mine = open.find((c) => new URL(c.url).pathname.startsWith('/app/'));
    if (mine) return mine.focus();
    return self.clients.openWindow('/app/');
  })());
});
