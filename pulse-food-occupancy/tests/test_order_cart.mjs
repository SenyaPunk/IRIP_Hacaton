import assert from 'node:assert/strict';
import test from 'node:test';
import { orderApi } from '../app/static/food-order.js';
import { closedNotice, dishPhoto, eligible, emptyCart, pickupSchedule, pickupTimes, quoteBody, readCart, repeatCart } from '../app/static/order-cart.js';
import { day, moscowDate, serverClock, time, timestamp, weekday } from '../app/static/moscow-time.js';
import { qrDataURL } from '../app/static/order-qr.js';

const tea = { dish_id: 'tea-black', name: 'Чай', qty: 2, state: 'active' };

test('В московскую полночь табло, заказы и график переходят на новый день независимо от зоны устройства', () => {
  const midnight = '2026-12-12T21:00:00Z';
  assert.equal(weekday(timestamp(midnight) - 1), 5);
  assert.equal(weekday(midnight), 6);
  assert.equal(weekday('2026-12-13T21:00:00Z'), 0);
  assert.equal(moscowDate(midnight), '2026-12-13');
  assert.equal(day(midnight), '13 декабря');
  assert.equal(time(midnight), '00:00');
  assert.equal(timestamp('2026-12-13T00:00:00'), timestamp(midnight));
  assert.equal(timestamp('2026-12-13'), timestamp(midnight));
  assert.equal(time('2026-12-13T04:05:00+07:00'), '00:05');
});

test('Синхронизация учитывает время сервера, между запросами часы идут в реальном темпе', t => {
  let tick = 150;
  t.mock.method(performance, 'now', () => tick);
  const clock = serverClock();
  clock.sync({ server_now: '2026-12-14T23:59:50+03:00', clock_speed: 1 });
  tick += 10000;
  assert.equal(time(clock.now()), '00:00');
  assert.equal(moscowDate(clock.now()), '2026-12-15');
  assert.equal(clock.now(), Date.parse('2026-12-14T21:00Z'));
});

test('Кафе показывает следующее открытие по расписанию и не предлагает выдачу до открытия', () => {
  const next = '2026-12-14T08:30:00+03:00';
  const closed = { open: false, accepting: true, next_open_at: next, last_pickup: '2026-12-14T16:30:00+03:00' };
  const morning = Date.parse('2026-12-14T03:00Z');
  assert.equal(closedNotice(morning, [closed]), 'Сегодня откроемся в 08:30 МСК.');
  assert.match(closedNotice(Date.parse('2026-12-12T18:00Z'), [closed]), /14 декабря в 08:30 МСК/);
  assert.deepEqual(pickupTimes(morning, [closed]), []);
  assert.equal(closedNotice(morning, [closed, { open: true }]), '');
});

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

test('Выдача учитывает закрытие точек и время сервера', () => {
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

test('Обычная выдача применяется к новой корзине и к восстановленной со старым выбором зала', () => {
  const saved = { items: [tea], dine: 'dine_in', mode: 'scheduled', wanted: '2026-12-14T11:00:00.000Z' };
  const cart = readCart({ getItem: () => JSON.stringify(saved) }, 'v78');
  assert.deepEqual(cart, { ...emptyCart(), items: [tea], mode: saved.mode, wanted: saved.wanted });
  assert.equal(quoteBody(emptyCart(), 1).dine, 'takeaway');
  assert.equal(quoteBody(cart, 2).dine, 'takeaway');
});

test('Повтор заказа исключает снятые позиции и запрашивает свежие цены и время', () => {
  const cart = repeatCart({ dine: 'dine_in', items: [tea, { ...tea, state: 'removed' }] });
  cart.earlier = true;
  cart.wanted = '2026-12-14T11:00:00Z';
  cart.halal = true;
  const body = quoteBody(cart, 4);
  assert.deepEqual(body, { items: [{ dish_id: tea.dish_id, qty: 2, halal: true }],
    mode: 'asap', wanted: null, allow_earlier: false, dine: 'takeaway', exclude_allergens: [], cart_version: 4 });
  cart.mode = 'scheduled';
  assert.equal(quoteBody(cart, 5).wanted, cart.wanted);
  assert.equal(quoteBody(cart, 5).allow_earlier, true);
});

test('Повторная отправка сохраняет ключ заказа и маршрут корпуса', async t => {
  const request = t.mock.method(globalThis, 'fetch', async () => Response.json({ order_id: 1 }));
  const api = orderApi('s20');
  const order = { idempotent: 'same-request', body: { items: [tea], dine: 'dine_in' } };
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

test('Меню точки питания показывает только её предложения, запрос расчёта называет точку', () => {
  const unik = { point_id: 'unik', floor: 1, halal: false, allergens: [] };
  const panda = { point_id: 'panda', floor: 1, halal: false, allergens: [] };
  const dish = { offers: [unik, panda] };
  assert.deepEqual(eligible(dish, emptyCart(), false, 'panda'), [panda]);
  assert.deepEqual(eligible(dish, emptyCart(), false), [unik, panda]);
  assert.equal(quoteBody(emptyCart(), 1, 'canteen').point, 'canteen');
  assert.equal('point' in quoteBody(emptyCart(), 1), false);
});

test('Фото блюда: загруженное сотрудником, общее из набора или значок категории', () => {
  const base = '/api/preorder/v78/api/v1';
  assert.match(dishPhoto('canteen-pie', '/dishes/canteen-pie/photo?v=17', 'snack', base),
    /<img src="\/api\/preorder\/v78\/api\/v1\/dishes\/canteen-pie\/photo\?v=17"/);
  assert.match(dishPhoto('canteen-tea', null, 'drink', base), /--dx:50%;--dy:100%/);
  assert.match(dishPhoto('panda-wok', null, 'hot', base), /#cat-hot/);
  assert.match(dishPhoto('x', null, '<b>', base), /#cat-hot/);
  // Чужие адреса и разметка из названия не попадают в страницу.
  assert.doesNotMatch(dishPhoto('x', 'https://evil.example/a.jpg', 'soup', base), /evil/);
  assert.doesNotMatch(dishPhoto('x', '/dishes/x/photo"><script>', 'soup', base), /script/);
});

test('Фото блюда уходит на сервер как есть, без JSON', async t => {
  const request = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }));
  const photo = new Blob([new Uint8Array([0xff, 0xd8, 0, 0xff])], { type: 'image/jpeg' });
  await orderApi('v78', 'demo')('/admin/menu/panda-wok/photo', { account: 'admin-panda', method: 'PUT', body: photo });
  const [, init] = request.mock.calls[0].arguments;
  assert.equal(init.method, 'PUT');
  assert.equal(init.body, photo);
  assert.equal(init.headers['Content-Type'], 'image/jpeg');
  assert.equal(init.headers['X-Food-Account'], 'admin-panda');
});
