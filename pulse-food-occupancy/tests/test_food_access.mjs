import assert from 'node:assert/strict';
import test from 'node:test';
import { foodAccess } from '../app/static/food-access.js';
import { saveTicket, ticketStore } from '../app/static/order-ticket.js';

test('Билет и QR доступны только в том же корпусе и той же сессии', t => {
  const rows = new Map();
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => rows.get(key) ?? null,
    setItem: (key, value) => rows.set(key, value),
    get length() { return rows.size; },
    key: i => [...rows.keys()][i],
  } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  });
  const campus = { id: 'v78' };
  const order = { order_id: 1, number: 12, ticket_version: 1, short_code: '151515',
    pickup_token: 'PF1' + 'A'.repeat(26), order_date: '2026-12-15',
    pickup_from: '2026-12-15T12:05:00+03:00', pickup_to: '2026-12-15T12:10:00+03:00' };
  assert.equal(saveTicket(campus, order, 'guest-a'), true);
  assert.equal(ticketStore(campus, 'guest-a').get(1).pickup_token, order.pickup_token);
  assert.deepEqual(ticketStore(campus, 'guest-b').list(), []);
  assert.deepEqual(ticketStore({ id: 's20' }, 'guest-a').list(), []);
  assert.throws(() => ticketStore(campus), /профиль/);
});

test('Без оплаты код хранится скрытым, после оплаты QR открывается и без сети', t => {
  const rows = new Map();
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => rows.get(key) ?? null,
    setItem: (key, value) => rows.set(key, value),
    removeItem: key => rows.delete(key),
    get length() { return rows.size; },
    key: i => [...rows.keys()][i],
  } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  });
  const campus = { id: 'v78' };
  const order = { order_id: 7, number: 207, ticket_version: 1, short_code: '262626', status: 'awaiting_payment',
    pickup_token: 'PF1' + 'B'.repeat(26), order_date: '2026-12-15',
    pickup_from: '2026-12-15T12:05:00+03:00', pickup_to: '2026-12-15T12:10:00+03:00' };
  assert.equal(saveTicket(campus, order, 'guest-a'), true);
  const store = ticketStore(campus, 'guest-a');
  assert.equal(store.get(7).paid, false);
  // Список без сети приходит без статуса: прежнее «не оплачен» сохраняется.
  assert.equal(store.save({ ...order, status: undefined }, store.get(7)), true);
  assert.equal(ticketStore(campus, 'guest-a').get(7).paid, false);
  assert.equal(store.save({ ...order, status: 'paid' }, store.get(7)), true);
  assert.equal(ticketStore(campus, 'guest-a').get(7).paid, true);
  // Билеты прошлых версий без отметки об оплате читаются как раньше.
  const key = 'pulse_pickup:v78:guest-a:7';
  const { paid, ...old } = JSON.parse(rows.get(key));
  rows.set(key, JSON.stringify(old));
  assert.equal(ticketStore(campus, 'guest-a').get(7).paid, undefined);
  rows.set(key, JSON.stringify({ ...old, paid: 'yes' }));
  assert.equal(ticketStore(campus, 'guest-a').get(7), undefined);
});

test('Прямая ссылка и переход с В-78 в другой корпус возвращают к загрузке', () => {
  for (const campus of [{id: 's20', order_enabled: false}, {id: 'mp1'}, null, {order_enabled: 'false'}]) {
    assert.deepEqual(foodAccess(campus, '#order'), {enabled: false, ordering: false, redirect: true});
    assert.equal(foodAccess(campus, '#occupancy').redirect, false);
  }
});

test('Доступные разделы следуют настройке сервера, по умолчанию открывается загрузка', () => {
  const campus = {id: 'v78', order_enabled: true};
  assert.deepEqual(foodAccess(campus, '#order'), {enabled: true, ordering: true, redirect: false});
  for (const hash of ['', '#occupancy', '#other']) {
    assert.deepEqual(foodAccess(campus, hash), {enabled: true, ordering: false, redirect: false});
  }
  assert.equal(foodAccess({...campus, order_enabled: false}, '#order').ordering, false);
});
