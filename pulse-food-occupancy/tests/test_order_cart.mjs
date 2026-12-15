import assert from 'node:assert/strict';
import test from 'node:test';
import { orderApi } from '../app/static/food-order.js';
import { eligible, emptyCart, pickupSchedule, pickupTimes, quoteBody, readCart, repeatCart } from '../app/static/order-cart.js';
import { qrDataURL } from '../app/static/order-qr.js';

const tea = { dish_id: 'tea-black', name: 'Чай', qty: 2, state: 'active' };

test('Корзины изолированы по корпусам, повреждённые записи не ломают меню', () => {
  const values = new Map([['v78', JSON.stringify({ items: [tea, { ...tea, qty: -1 }] })], ['s20', '{']]);
  const storage = { getItem: key => values.get(key) };
  assert.deepEqual(readCart(storage, 'v78').items, [tea]);
  assert.deepEqual(readCart(storage, 'mp1'), emptyCart());
  assert.deepEqual(readCart(storage, 's20'), emptyCart());
  assert.deepEqual(readCart(undefined, 'mp1'), emptyCart());
});

test('Фильтры должны одновременно выполняться для одного предложения', () => {
  const floor1 = { floor: 1, halal: false, allergens: [] };
  const lower = { floor: -1, halal: true, allergens: ['gluten'] };
  const dish = { offers: [floor1, lower] };
  const cart = { ...emptyCart(), halal: true };
  assert.deepEqual(eligible(dish, cart, true), []);
  assert.deepEqual(eligible(dish, cart, false), [lower]);
  cart.exclude = ['gluten'];
  assert.deepEqual(eligible(dish, cart, false), []);
});

test('Выдача учитывает закрытие стоек и время сервера', () => {
  const now = Date.parse('2026-12-14T11:57:10+03:00');
  const points = [
    { accepting: true, last_pickup: '2026-12-14T12:15:00+03:00' },
    { accepting: false, last_pickup: '2026-12-14T16:30:00+03:00' },
  ];
  assert.deepEqual(pickupTimes(now, points), ['2026-12-14T09:10:00.000Z', '2026-12-14T09:15:00.000Z']);
  assert.deepEqual(pickupTimes(now, []), []);
});

test('Недоступные интервалы остаются в списке, выбрать можно только предложенные сервером', () => {
  const times = ['2026-12-14T09:10:00.000Z', '2026-12-14T09:15:00.000Z', '2026-12-14T09:20:00.000Z'];
  const choices = pickupSchedule(times, ['2026-12-14T12:15:00+03:00', '2026-12-14T12:30:00+03:00']);
  assert.deepEqual(choices.map(c => c.iso), times);
  assert.deepEqual(choices.map(c => c.disabled), [true, false, true]);
  assert.ok(pickupSchedule(times, []).every(c => c.disabled));
});

test('Повтор заказа исключает снятые позиции и запрашивает свежие цены и время', () => {
  const cart = repeatCart({ dine: 'dine_in', items: [tea, { ...tea, state: 'removed' }] });
  cart.earlier = true;
  cart.wanted = '2026-12-14T11:00:00Z';
  cart.halal = true;
  const body = quoteBody(cart, 4);
  assert.deepEqual(body, { items: [{ dish_id: tea.dish_id, qty: 2, halal: true }],
    mode: 'asap', wanted: null, allow_earlier: false, dine: 'dine_in', exclude_allergens: [], cart_version: 4 });
  cart.mode = 'scheduled';
  assert.equal(quoteBody(cart, 5).wanted, cart.wanted);
  assert.equal(quoteBody(cart, 5).allow_earlier, true);
});

test('Повторная отправка сохраняет ключ заказа и маршрут корпуса', async t => {
  const request = t.mock.method(globalThis, 'fetch', async () => Response.json({ order_id: 1 }));
  const api = orderApi('s20');
  const order = { idempotent: 'same-request', body: { items: [tea] } };
  await api('/orders', order);
  await api('/orders', order);
  assert.equal(request.mock.calls.length, 2);
  for (const { arguments: [path, init] } of request.mock.calls) {
    assert.equal(path, '/api/preorder/s20/api/v1/orders');
    assert.equal(init.method, 'POST');
    assert.equal(init.headers['X-Food-Account'], 'student-1');
    assert.equal(init.headers['Idempotency-Key'], order.idempotent);
    assert.deepEqual(JSON.parse(init.body), order.body);
  }
});

test('Оператор передаёт роль и сессию, ошибки сервера видны клиенту', async t => {
  t.mock.method(globalThis, 'fetch', async (path, { headers }) => {
    assert.equal(path, '/api/preorder/mp1/api/v1/kitchen/queue');
    assert.equal(headers.Authorization, 'Bearer demo');
    assert.equal(headers['X-Food-Account'], 'cook-floor-1');
    return Response.json({ error: { code: 'forbidden', message: 'Нет доступа' } }, { status: 403 });
  });
  const api = orderApi('mp1', 'demo');
  await assert.rejects(api('/kitchen/queue', { account: 'cook-floor-1' }),
    { status: 403, code: 'forbidden', message: 'Нет доступа' });
});

test('Изображение QR генерируется локально и зависит от кода выдачи', async t => {
  const request = t.mock.method(globalThis, 'fetch', () => { throw new Error('Внешний запрос'); });
  const first = await qrDataURL('PF1' + 'A'.repeat(26));
  assert.match(first, /^data:image\/gif;base64,R0lG/);
  assert.notEqual(await qrDataURL('PF1' + 'B'.repeat(26)), first);
  assert.equal(request.mock.calls.length, 0);
});
