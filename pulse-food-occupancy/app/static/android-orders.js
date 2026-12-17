// Only the Android app injects this origin-scoped channel. Never transfer tokens or pickup codes.
const channel = globalThis.PulseOrders;
export const isAndroidApp = typeof channel?.postMessage === 'function';
export let androidPush = 'off';
let current = '';
const sent = new Set();

if (isAndroidApp) channel.onmessage = ({ data }) => {
  if (!['on', 'off'].includes(data) || androidPush === data) return;
  androidPush = data;
  window.dispatchEvent(new Event('food-notifications'));
};

export function watchOrders(account, result) {
  if (!isAndroidApp || !current || current !== account) return;
  for (const order of result?.orders ?? [result]) {
    if (!Number.isSafeInteger(order?.order_id) || sent.has(order.order_id)) continue;
    if (!['awaiting_payment', 'paid', 'awaiting_decision', 'cooking', 'ready'].includes(order.status)) continue;
    sent.add(order.order_id);
    channel.postMessage((order.status === 'ready' ? 'catchup:' : 'watch:') + account);
  }
}

export function androidSession(account = '') {
  if (!isAndroidApp) return;
  current = account;
  sent.clear();
  channel.postMessage('session:' + current);
  if (!current) return;
  // Restore an existing order even when the student opens the occupancy page.
  fetch('/api/preorder/v78/api/v1/orders', {
    cache: 'no-store', headers: { 'X-Food-Account': 'student-1', 'X-Expected-Account': account },
  }).then(r => r.ok ? r.json() : null).then(data => watchOrders(account, data)).catch(() => {});
}

export function enableAndroidPush() {
  if (isAndroidApp && current) channel.postMessage('enable:' + current);
}
