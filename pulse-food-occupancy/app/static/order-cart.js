// Части заказа, общие для меню, корзины и повторного заказа.
import { day, moscowDate, time, timestamp } from './moscow-time.js';

export const dishes = ['sandwich-chicken', 'omelet', 'soup-day', 'pizza', 'plov',
  'croissant', 'apple-puff', 'tea-black', 'mors', 'coffee'];

// Порядок сохраняет состав меню и фильтры аллергенов из исходного проекта.
export const allergens = {
  gluten: 'Глютен', eggs: 'Яйца', milk: 'Молоко', celery: 'Сельдерей',
  soy: 'Соя', sesame: 'Кунжут', fish: 'Рыба', nuts: 'Орехи',
};
export const categories = {
  hot: 'Горячее', soup: 'Супы', salad: 'Салаты', snack: 'Перекусы', dessert: 'Десерты', drink: 'Напитки',
};
// Одинаковые блюда разных точек используют общую фотографию из набора.
const aliases = { 'canteen-noodle': 'soup-day', 'canteen-tea': 'tea-black' };

// Фото блюда: загруженное сотрудником, из набора или значок категории.
export function dishPhoto(id, photoUrl, category, apiBase) {
  if (typeof photoUrl === 'string' && /^\/dishes\/[\w-]+\/photo(\?v=\d+)?$/.test(photoUrl))
    return `<span class="fm-photo fm-photo-own" aria-hidden="true"><img src="${apiBase}${photoUrl}" alt="" loading="lazy"></span>`;
  const pos = dishes.indexOf(aliases[id] || id);
  if (pos >= 0)
    return `<span class="fm-photo" aria-hidden="true" style="--dx:${pos % 5 * 25}%;--dy:${pos >= 5 ? 100 : 0}%"></span>`;
  const kind = Object.hasOwn(categories, category) ? category : 'hot';
  return `<span class="fm-photo fm-photo-none" aria-hidden="true"><svg class="icon"><use href="/static/icons.svg#cat-${kind}"/></svg></span>`;
}

export function eligible(dish, cart, firstFloor, point) {
  return dish.offers.filter(o => (!point || o.point_id === point) && (!firstFloor || o.floor === 1) && (!cart.halal || o.halal)
    && !o.allergens.some(a => cart.exclude.includes(a)));
}

export function emptyCart() {
  return { items: [], mode: 'asap', wanted: null, earlier: false, halal: false, exclude: [] };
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
      wanted: Number.isFinite(timestamp(saved.wanted)) ? new Date(timestamp(saved.wanted)).toISOString() : null,
      earlier: Boolean(saved.earlier), halal: Boolean(saved.halal),
      exclude: Object.keys(allergens).filter(a => saved.exclude?.includes(a)),
    };
  } catch { return clean; }
}

export function repeatCart(order) {
  const items = order.items.filter(item => item.state === 'active')
    .map(({ dish_id, name, qty, halal }) => ({ dish_id, name, qty, halal }));
  return { ...emptyCart(), items };
}

export function quoteBody(cart, version, point) {
  return {
    ...(point ? { point } : {}),
    items: cart.items.map(({ dish_id, qty, halal }) => ({ dish_id, qty, halal: cart.halal || Boolean(halal) })),
    mode: cart.mode, wanted: cart.mode === 'scheduled' ? cart.wanted : null,
    allow_earlier: cart.mode === 'scheduled' && cart.earlier,
    dine: 'takeaway', exclude_allergens: cart.exclude, cart_version: version,
  };
}

// Не обещаем открытие завтра: расписание точек может различаться, а в выходные кафе закрыто.
export function closedNotice(now, cafes) {
  if (!cafes.length || cafes.some(c => c.open && (!c.last_pickup || timestamp(c.last_pickup) >= now))) return '';
  const next = Math.min(...cafes.map(c => timestamp(c.next_open_at)).filter(t => t > now));
  if (!Number.isFinite(next)) return 'Сейчас заказы не принимаются.';
  if (moscowDate(next) === moscowDate(now)) return `Сегодня откроемся в ${time(next)} МСК.`;
  return `Приём заказов на сегодня завершён. Откроемся ${day(next)} в ${time(next)} МСК.`;
}

export function pickupTimes(now, cafes) {
  const step = 5 * 60000;
  const start = Math.ceil((now + 2 * step) / step) * step;
  const last = Math.max(0, ...cafes.filter(c => c.open !== false && c.accepting && c.last_pickup)
    .map(c => timestamp(c.last_pickup)));
  const times = [];
  for (let t = start; t <= last && times.length < 288; t += step) times.push(new Date(t).toISOString());
  return times;
}

// Список в браузере использует UTC, сервер возвращает московское время.
export function pickupSchedule(times, available) {
  const starts = new Set(available.map(timestamp));
  return times.map(iso => ({ iso, disabled: !starts.has(timestamp(iso)) }));
}
