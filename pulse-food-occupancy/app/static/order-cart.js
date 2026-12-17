import { day, moscowDate, time, timestamp } from './moscow-time.js';
// Части заказа, общие для меню, корзины и повторного заказа.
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
// Фото блюда: загруженное сотрудником, фото меню точки, из набора или значок категории.
export function dishPhoto(id, photoUrl, category, apiBase) {
  if (typeof photoUrl === 'string' && /^\/dishes\/[\w-]+\/photo(\?v=\d+)?$/.test(photoUrl))
    return `<span class="fm-photo fm-photo-own" aria-hidden="true"><img src="${apiBase}${photoUrl}" alt="" loading="lazy"></span>`;
  if (typeof photoUrl === 'string' && /^\/static\/menu\/[\w-]+\/[\w-]+\.jpg$/.test(photoUrl))
    return `<span class="fm-photo fm-photo-own" aria-hidden="true"><img src="${photoUrl}" alt="" loading="lazy"></span>`;
  const pos = dishes.indexOf(id);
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
        Number.isSafeInteger(i.qty) && i.qty > 0 && i.qty <= 20),
      mode: saved.mode === 'scheduled' ? 'scheduled' : 'asap',
      wanted: Number.isFinite(timestamp(saved.wanted)) ? new Date(timestamp(saved.wanted)).toISOString() : null,
      earlier: Boolean(saved.earlier), halal: Boolean(saved.halal),
      exclude: Object.keys(allergens).filter(a => saved.exclude?.includes(a)),
    };
  } catch { return clean; }
}

// Если меню открыли заново, дожидаемся сохранений предыдущего экрана того же аккаунта.
const savingCarts = new Map();

export function accountCarts(campus, account, onStatus) {
  const url = '/api/preferences/carts/' + encodeURIComponent(campus);
  const scope = account + ':' + campus;
  const entries = new Map();

  async function request(point, body) {
    const headers = { 'X-Expected-Account': account };
    const options = { headers, cache: 'no-store', credentials: 'same-origin' };
    if (body) {
      headers['Content-Type'] = 'application/json';
      Object.assign(options, { method: 'PUT', body: JSON.stringify(body), keepalive: true });
    }
    let response, data;
    try {
      response = await fetch(url + (point ? '/' + encodeURIComponent(point) : ''), options);
      data = await response.json();
    } catch {
      throw new Error(body ? 'Не удалось сохранить корзину. Проверьте подключение.' :
        'Не удалось загрузить корзину. Проверьте подключение.');
    }
    if (!response.ok) {
      const message = typeof data.detail === 'string' ? data.detail : 'Корзина недоступна.';
      throw Object.assign(new Error(message), { status: response.status });
    }
    return data;
  }

  async function load() {
    await Promise.all(savingCarts.get(scope) || []);
    const { carts, point } = await request();
    entries.clear();
    for (const [id, { cart, revision }] of Object.entries(carts)) {
      if (cart.wanted) cart.wanted = new Date(cart.wanted).toISOString();
      entries.set(id, { cart: { ...cart, exclude: [] }, revision });
    }
    return point;
  }

  function entry(point) {
    if (!entries.has(point)) entries.set(point, { cart: emptyCart(), revision: 0 });
    return entries.get(point);
  }

  // Запросы одной точки последовательны. Промежуточные нажатия «+» объединяем до отправки.
  // Снимок в пути не меняем, иначе при потере ответа нельзя будет повторить запрос.
  async function write(point, row) {
    try {
      while (row.sending || row.queued) {
        if (!row.sending) {
          row.sending = { revision: row.revision, cart: row.queued };
          row.queued = null;
        }
        const result = await request(point, row.sending);
        row.revision = result.revision;
        row.sending = null;
      }
      row.error = null;
    } catch (error) {
      row.error = error;
    }
  }

  function save(point, cart) {
    const row = entry(point);
    row.cart = cart;
    const { exclude, ...draft } = cart; // Исключённые аллергены не передаём в профиль.
    row.queued = structuredClone(draft);
    if (row.task) return row.task;
    if (!savingCarts.has(scope)) savingCarts.set(scope, new Set());
    const tasks = savingCarts.get(scope);
    row.task = write(point, row).finally(() => {
      tasks.delete(row.task);
      if (!tasks.size) savingCarts.delete(scope);
      row.task = null;
      onStatus?.(point);
    });
    tasks.add(row.task);
    return row.task;
  }

  return {
    load, save,
    cart: point => entry(point).cart,
    revision: point => entry(point).revision,
    error: point => entry(point).error,
    wait: point => entry(point).task,
  };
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
    // Заказ только на вынос: в зале еду не оформляем.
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
  const last = Math.max(0, ...cafes.filter(c => c.open !== false && c.accepting && c.last_pickup).map(c => timestamp(c.last_pickup)));
  const times = [];
  for (let t = start; t <= last && times.length < 288; t += step) times.push(new Date(t).toISOString());
  return times;
}

// Список в браузере использует UTC, сервер возвращает московское время.
export function pickupSchedule(times, available) {
  const starts = new Set(available.map(timestamp));
  return times.map(iso => ({ iso, disabled: !starts.has(timestamp(iso)) }));
}
