// Уведомления о заказе на экран блокировки (Web Push). Сеть и кэш не перехватываются:
// без fetch-обработчика страница всегда загружается с сервера, как и раньше.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

// Уже поставленные в очередь уведомления старой версии для обоих этажей Юника.
function notificationText(value) {
  return String(value ?? '').replace(/[\u2013\u2014\u2212]/g, '-').replaceAll('\u00b7', '/')
    .replace(/(этаж -?1), стойка [АБ](?=[.,]|$)/gi, '$1');
}

self.addEventListener('push', event => {
  let data;
  try { data = event.data.json(); } catch { return; }
  event.waitUntil((async () => {
    // Снимаем устаревшее, например приглашение на выдачу после отмены «Готово».
    for (const tag of data.close_tags ?? []) {
      for (const shown of await self.registration.getNotifications({ tag })) shown.close();
    }
    // Срок вышел: TTL и так не даёт push-сервису доставить старое, это вторая проверка.
    if (data.expires_real && Date.parse(data.expires_real) <= Date.now()) return;
    await self.registration.showNotification(notificationText(data.title || 'Питание'), {
      body: notificationText(data.body || data.text), tag: data.tag, renotify: Boolean(data.tag),
      icon: '/static/assets/mirea.png', data: { url: data.url },
    });
  })());
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const url = new URL(event.notification.data?.url || '/services/food#order', self.location.origin);
  if (url.origin !== self.location.origin) return;
  if (url.pathname === '/services/food' && url.hash === '#order' && !url.searchParams.has('orders')) {
    url.searchParams.set('orders', '');
  }
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const open = windows.find(w => new URL(w.url).pathname === url.pathname);
    if (open) {
      const target = await open.navigate(url.href).catch(() => null);
      if (target) return target.focus();
    }
    return self.clients.openWindow(url.href);
  })());
});
