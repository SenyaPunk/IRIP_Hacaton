// «Включить уведомления»: разрешение спрашиваем только по нажатию, подписку сохраняет сервер.
// «Уведомления включены» показываем, только когда сервер подтвердил подписку.
const isIos = () => /iPhone|iPad|iPod/.test(navigator.userAgent);
const standalone = () => Boolean(navigator.standalone) || matchMedia('(display-mode: standalone)').matches;
const supported = () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;

export const pushText = {
  denied: 'Уведомления запрещены в настройках браузера. Статус заказа обновится на этой странице.',
  unsupported: 'Этот браузер не показывает уведомления. Статус заказа обновится на этой странице.',
  'ios-home': 'На iPhone уведомления приходят, если добавить «Питание» на экран «Домой»: «Поделиться» → «На экран „Домой“».',
};

function keyBytes(base64url) {
  const padded = (base64url + '='.repeat((4 - base64url.length % 4) % 4)).replace(/-/g, '+').replace(/_/g, '/');
  return Uint8Array.from(atob(padded), c => c.charCodeAt(0));
}

async function registration() {
  await navigator.serviceWorker.register('/sw.js');
  const timeout = new Promise(resolve => setTimeout(() => resolve(null), 4000));
  return Promise.race([navigator.serviceWorker.ready, timeout]);
}

async function saveOnServer(api, subscription) {
  const { endpoint, keys } = subscription.toJSON();
  if (!endpoint || !keys?.p256dh || !keys?.auth) return false;
  await api('/me/push-subscriptions', { body: { endpoint, keys: { p256dh: keys.p256dh, auth: keys.auth } } });
  return true;
}

/** Состояние уведомлений на этом устройстве: on, off, denied, unsupported, ios-home или no-key (стенд без push). */
export async function pushState(api) {
  if (isIos() && !standalone()) return 'ios-home';
  if (!supported()) return 'unsupported';
  try {
    if (!(await api('/push/key')).public_key) return 'no-key';
    if (Notification.permission === 'denied') return 'denied';
    if (Notification.permission !== 'granted') return 'off';
    const subscription = await (await registration())?.pushManager.getSubscription();
    return subscription && await saveOnServer(api, subscription) ? 'on' : 'off';
  } catch {
    return 'off';
  }
}

export async function enablePush(api) {
  if (isIos() && !standalone()) return 'ios-home';
  if (!supported()) return 'unsupported';
  const key = (await api('/push/key')).public_key;
  if (!key) return 'no-key';
  const permission = await Notification.requestPermission();
  if (permission !== 'granted') return permission === 'denied' ? 'denied' : 'off';
  const reg = await registration();
  if (!reg) return 'unsupported';
  const subscription = await reg.pushManager.getSubscription()
    ?? await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(key) });
  return await saveOnServer(api, subscription) ? 'on' : 'off';
}
