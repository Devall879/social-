self.addEventListener('push', (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_error) {
    payload = { body: event.data ? event.data.text() : '' };
  }

  const title = payload.title || 'New activity on gather';
  const options = {
    body: payload.body || 'You have something new waiting.',
    icon: '/static/gather-icon.svg',
    badge: '/static/gather-icon.svg',
    vibrate: [180, 90, 180],
    requireInteraction: true,
    data: { url: payload.url || '/home' },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || '/home', self.location.origin);
  const safeTarget = target.origin === self.location.origin ? target.href : `${self.location.origin}/home`;

  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of windows) {
      if ('navigate' in client) await client.navigate(safeTarget);
      return client.focus();
    }
    return self.clients.openWindow(safeTarget);
  })());
});
