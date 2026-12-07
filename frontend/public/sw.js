/**
 * Service worker: only Web Push. It shows the notification the backend sends (title, body, url)
 * and, on tap, focuses an open panel tab or opens the url. It has no fetch handler and caches
 * nothing, so the app is installable but does not work offline.
 */
self.addEventListener('push', (event) => {
  let data = { title: 'TuyoYa OS', body: '', url: '/resumen' };
  try { data = { ...data, ...event.data.json() }; } catch (e) { /* keep defaults */ }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/icon.svg',
      badge: '/icon.svg',
      data: { url: data.url },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/resumen';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
      for (const client of list) {
        if ('focus' in client) { client.navigate(url); return client.focus(); }
      }
      return self.clients.openWindow(url);
    }),
  );
});
