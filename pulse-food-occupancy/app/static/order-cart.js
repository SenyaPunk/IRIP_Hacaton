// Части заказа, общие для меню, корзины и повторного заказа.
export const dishes = ['sandwich-chicken', 'omelet', 'soup-day', 'pizza', 'plov',
  'croissant', 'apple-puff', 'tea-black', 'mors', 'coffee'];

export const allergens = { gluten: 'Глютен', eggs: 'Яйца', milk: 'Молоко', celery: 'Сельдерей' };
export const categories = ['Все', 'Горячее', 'Перекусы', 'Напитки'];
export function category(id) {
  if (['coffee', 'tea-black', 'mors'].includes(id)) return 3;
  if (['sandwich-chicken', 'croissant', 'apple-puff'].includes(id)) return 2;
  return 1;
}

export function eligible(dish, cart, firstFloor) {
  return dish.offers.filter(o => (!firstFloor || o.floor === 1) && (!cart.halal || o.halal)
    && !o.allergens.some(a => cart.exclude.includes(a)));
}

export function emptyCart() {
  return { items: [], dine: 'takeaway', mode: 'asap', wanted: null, earlier: false, halal: false, exclude: [] };
}

export function readCart(storage, key) {
  const clean = emptyCart();
  try {
    const saved = JSON.parse(storage.getItem(key));
    if (!Array.isArray(saved?.items)) return clean;
    return {
      items: saved.items.filter(i => typeof i.dish_id === 'string' && typeof i.name === 'string' &&
        Number.isSafeInteger(i.qty) && i.qty > 0 && i.qty <= 20).slice(0, 20),
      mode: saved.mode === 'scheduled' ? 'scheduled' : 'asap',
      dine: saved.dine === 'dine_in' ? 'dine_in' : 'takeaway',
      wanted: Number.isFinite(Date.parse(saved.wanted)) ? saved.wanted : null,
      earlier: Boolean(saved.earlier), halal: Boolean(saved.halal),
      exclude: Object.keys(allergens).filter(a => saved.exclude?.includes(a)),
    };
  } catch { return clean; }
}

export function repeatCart(order) {
  const items = order.items.filter(item => item.state === 'active')
    .map(({ dish_id, name, qty, halal }) => ({ dish_id, name, qty, halal }));
  return { ...emptyCart(), items, dine: order.dine };
}

export function quoteBody(cart, version) {
  return {
    items: cart.items.map(({ dish_id, qty, halal }) => ({ dish_id, qty, halal: cart.halal || Boolean(halal) })),
    mode: cart.mode, wanted: cart.mode === 'scheduled' ? cart.wanted : null,
    allow_earlier: cart.mode === 'scheduled' && cart.earlier,
    dine: cart.dine, exclude_allergens: cart.exclude, cart_version: version,
  };
}

export function pickupTimes(now, cafes) {
  const step = 5 * 60000;
  const start = Math.ceil((now + 2 * step) / step) * step;
  const last = Math.max(0, ...cafes.filter(c => c.accepting && c.last_pickup).map(c => Date.parse(c.last_pickup)));
  const times = [];
  for (let t = start; t <= last && times.length < 288; t += step) times.push(new Date(t).toISOString());
  return times;
}

// Список в браузере использует UTC, сервер возвращает московское время.
export function pickupSchedule(times, available) {
  const starts = new Set(available.map(Date.parse));
  return times.map(iso => ({ iso, disabled: !starts.has(Date.parse(iso)) }));
}
