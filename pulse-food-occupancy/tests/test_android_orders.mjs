import test from 'node:test';
import assert from 'node:assert/strict';

test('Обычный браузер работает без канала Android и дополнительных запросов', async () => {
  const mod = await import('../app/static/android-orders.js?browser');
  assert.equal(mod.isAndroidApp, false);
  mod.androidSession('user-a');
  mod.watchOrders('user-a', { order_id: 1, status: 'paid' });
  mod.enableAndroidPush();
});

test('Android отслеживает свои заказы без повторов и игнорирует запоздалый ответ после выхода', async t => {
  const sent = [];
  globalThis.PulseOrders = { postMessage: value => sent.push(value) };
  t.after(() => { delete globalThis.PulseOrders; });
  const mod = await import('../app/static/android-orders.js?app');
  const requests = [];
  t.mock.method(globalThis, 'fetch', (_, options) => new Promise(resolve => {
    requests.push(data => resolve({ ok: true, json: () => data }));
    assert.equal(options.headers['X-Expected-Account'], 'user-a');
  }));
  mod.androidSession('user-a');
  requests[0]({ orders: [{ order_id: 11, status: 'paid' }, { order_id: 6, status: 'issued' }] });
  await new Promise(resolve => setImmediate(resolve));
  mod.watchOrders('user-a', { order_id: 11, status: 'cooking' });
  mod.watchOrders('user-a', { order_id: 12, status: 'awaiting_payment' });
  mod.watchOrders('user-b', { order_id: 13, status: 'paid' });
  mod.watchOrders('user-a', { order_id: 14, status: 'ready' });
  mod.enableAndroidPush();
  mod.androidSession('user-a');
  mod.androidSession('');
  requests[1]({ orders: [{ order_id: 15, status: 'paid' }] });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, ['session:user-a', 'watch:user-a', 'watch:user-a', 'catchup:user-a',
    'enable:user-a', 'session:user-a', 'session:']);
});
