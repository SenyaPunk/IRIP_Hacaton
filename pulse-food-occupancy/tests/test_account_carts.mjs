import assert from 'node:assert/strict';
import test from 'node:test';
import { accountCarts, emptyCart } from '../app/static/order-cart.js';

const tea = { dish_id: 'tea-black', name: 'Чай', qty: 1 };
const soup = { dish_id: 'st-borscht', name: 'Борщ', qty: 1 };

test('Быстрые изменения и переключения точек не смешивают корзины', async t => {
  const first = Promise.withResolvers();
  const sent = [];
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    const body = JSON.parse(options.body);
    sent.push({ path, ...body, options });
    if (sent.length === 1) await first.promise;
    return Response.json({ revision: body.revision + 1 });
  });
  const server = accountCarts('v78', 'user-1');
  const cart = { ...emptyCart(), items: [{ ...tea }], exclude: ['milk'] };
  const saving = server.save('unik', cart);
  cart.items[0].qty = 2;
  server.save('unik', cart);
  await server.save('canteen', { ...emptyCart(), items: [soup] });
  assert.equal(server.cart('unik').items[0].qty, 2);
  cart.items[0].qty = 3;
  server.save('unik', cart);
  assert.equal(sent.length, 2);
  first.resolve();
  await saving;
  assert.deepEqual(sent.map(r => [r.path, r.revision, r.cart.items]), [
    ['/api/preferences/carts/v78/unik', 0, [tea]],
    ['/api/preferences/carts/v78/canteen', 0, [soup]],
    ['/api/preferences/carts/v78/unik', 1, [{ ...tea, qty: 3 }]],
  ]);
  for (const { options, cart } of sent) {
    assert.equal(options.headers['X-Expected-Account'], 'user-1');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.keepalive, true);
    assert.equal('exclude' in cart, false);
  }
  assert.equal(server.revision('unik'), 2);
  assert.equal(server.revision('canteen'), 1);
  await server.save('unik', emptyCart());
  assert.deepEqual(sent.at(-1).cart.items, []);
  assert.deepEqual(server.cart('canteen').items, [soup]);
});

test('Повторное открытие ждёт записи своего аккаунта, другой студент загружает свою корзину сразу', async t => {
  const write = Promise.withResolvers();
  const reads = [];
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    if (options.method === 'PUT') return write.promise;
    const account = options.headers['X-Expected-Account'];
    reads.push(account);
    if (account === 'user-2') return Response.json({ point: null, carts: {} });
    const cart = { ...emptyCart(), items: [tea], mode: 'scheduled', wanted: '2026-12-17T12:05:00+03:00' };
    return Response.json({ point: 'unik', carts: { unik: { cart, revision: 1 } } });
  });
  accountCarts('v78', 'user-1').save('unik', { ...emptyCart(), items: [tea] });
  const same = accountCarts('v78', 'user-1');
  const loading = same.load();
  const other = accountCarts('v78', 'user-2');
  assert.equal(await other.load(), null);
  assert.deepEqual(reads, ['user-2']);
  assert.deepEqual(other.cart('unik'), emptyCart());
  write.resolve(Response.json({ revision: 1 }));
  assert.equal(await loading, 'unik');
  assert.deepEqual(reads, ['user-2', 'user-1']);
  assert.deepEqual(same.cart('unik').items, [tea]);
  assert.equal(same.cart('unik').wanted, '2026-12-17T09:05:00.000Z');
  assert.equal(same.revision('unik'), 1);
});

test('После потери ответа повторяем исходный запрос перед отправкой новых правок', async t => {
  const sent = [];
  t.mock.method(globalThis, 'fetch', async (_, { body }) => {
    sent.push(JSON.parse(body));
    if (sent.length === 1) throw new Error('Вне сети');
    return Response.json({ revision: sent.at(-1).revision + 1 });
  });
  const server = accountCarts('v78', 'user-1');
  const cart = { ...emptyCart(), items: [{ ...tea }] };
  await server.save('unik', cart);
  assert.match(server.error('unik').message, /сохранить/);
  cart.items[0].qty = 3;
  await server.save('unik', cart);
  assert.deepEqual(sent[0], sent[1]);
  assert.equal(sent[2].revision, 1);
  assert.equal(sent[2].cart.items[0].qty, 3);
  assert.equal(server.error('unik'), null);
});

test('При конфликте старая вкладка не пытается перезаписать новую версию', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: 'Изменена в другой вкладке' }, { status: 409 }));
  const server = accountCarts('v78', 'user-1');
  await server.save('unik', { ...emptyCart(), items: [tea] });
  assert.equal(server.error('unik').status, 409);
  assert.equal(server.revision('unik'), 0);
  assert.equal(fetch.mock.calls.length, 1);
  assert.deepEqual(server.cart('unik').items, [tea]);
});
