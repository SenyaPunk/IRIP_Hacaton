import { saveTicket } from './order-ticket.js?v=10';
import { orderSelect } from './order-select.js?v=2';
import { morph } from './morph.js';
import { pickupPlace } from './food-labels.js';
import { accountCarts, allergens, categories, dishPhoto, dishes, eligible, emptyCart, pickupSchedule, pickupTimes,
  closedNotice, quoteBody, readCart, repeatCart } from './order-cart.js?v=5';

import { time, timestamp } from './moscow-time.js';
const rub = n => Number(n).toLocaleString('ru-RU') + ' ₽';
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"/></svg>`;
const floorLabel = floors => (floors.length > 1 ? 'Этажи ' : 'Этаж ') + floors.join(' и ');
const history = '<button class="link fm-history" data-act="history">Мои заказы</button>';
const checks = (name, label, active) =>
  `<label class="fm-check"><input type="checkbox" name="${name}" ${active ? 'checked' : ''}>${label}</label>`;
const switcher = (action, current, options) => `<div class="segmented">
  ${options.map(([value, name]) => `<button data-act="${action}" data-value="${value}"
    aria-pressed="${current === value}">${name}</button>`).join('')}</div>`;

const groups = Object.keys(categories);
// Сначала категории в порядке меню, внутри - привычный порядок блюд Юника, затем по алфавиту.
const order = (a, b) => groups.indexOf(a.category) - groups.indexOf(b.category)
  || (dishes.indexOf(a.dish_id) + 1 || 99) - (dishes.indexOf(b.dish_id) + 1 || 99)
  || a.name.localeCompare(b.name, 'ru');

export function renderMenu(root, { api, campus, account, escapeText, repeat, ticket, onReady, scrollRoot }) {
  const esc = s => escapeText(s ?? '').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const apiBase = '/api/preorder/' + encodeURIComponent(campus.id) + '/api/v1';
  const base = 'pulse_order_cart:' + campus.id + ':' + account;
  const remote = account?.startsWith('user-') ? accountCarts(campus.id, account, drawSyncStatus) : null;
  const pointKey = 'pulse_order_point:' + campus.id + (remote ? ':' + account : '');
  let storage, point = null;
  try {
    storage = sessionStorage;
    point = localStorage.getItem(pointKey);
  } catch { /* Можно заказать и без хранилища. */ }
  // У каждой точки питания своё меню, поэтому и корзина у каждой своя.
  const key = () => base + (point ? ':' + point : '');
  let cart = remote ? emptyCart() : readCart(storage, key());
  let items = [], cafes = [], points = [], breaks = [], times = [], firstFloor = false, group = '';
  // stale: на экране прежний расчёт, новый ещё в пути. Корзина не схлопывается, но оформить нельзя.
  let active = 0, quote, choice, quoteError = '', note = '', loading = true, stale = false;
  let serverNow = Date.now, version = 0, pending, busy = false, closed = false, timer, refresh;
  const controller = new AbortController();
  const $ = selector => root.querySelector(selector);
  const save = () => {
    if (remote) {
      try { storage?.setItem(key() + ':exclude', JSON.stringify(cart.exclude)); } catch { /* Только в памяти. */ }
      return remote.save(point, cart);
    }
    try { storage?.setItem(key(), JSON.stringify(cart)); } catch { /* Без sessionStorage. */ }
  };
  // Пока подтверждение не пришло, повторяем только исходный запрос с тем же ключом.
  const pendingKey = () => key() + ':submit';
  function rememberAttempt(attempt) {
    try {
      if (attempt) storage?.setItem(pendingKey(), JSON.stringify(attempt));
      else if (pending?.idempotent === JSON.parse(storage?.getItem(pendingKey()) || 'null')?.idempotent)
        storage?.removeItem(pendingKey());
    } catch { /* Сохраняем в памяти до выхода из раздела. */ }
    pending = attempt;
  }
  const pickup = id => {
    const cafe = cafes.find(c => c.id === id);
    return cafe ? pickupPlace(cafe, campus.id) : { name: 'Точка выдачи', title: 'Точка выдачи', detail: '' };
  };
  const pickupLine = ({ name, detail }) => `${esc(name)}<small>${esc(detail)}</small>`;
  const dish = id => items.find(d => d.dish_id === id);
  const line = id => cart.items.find(i => i.dish_id === id);
  const filtered = () => cart.halal || firstFloor || cart.exclude.length;
  const option = () => cart.mode === 'scheduled' && !cart.wanted ? null :
    quote?.options.find(o => o.cafe_id === choice) || quote?.options[0];
  const pointCafes = () => cafes.filter(c => !point || c.point_id === point);
  const pickupCafes = () => pointCafes().filter(c => !firstFloor || c.floor === 1);
  const current = () => points.find(p => p.id === point);
  const menuItems = () => items.filter(d => d.offers.some(o => !point || o.point_id === point));

  function updateTime(result) {
    const start = timestamp(result.server_now), stamp = performance.now();
    serverNow = () => start + (performance.now() - stamp) * (result.clock_speed ?? 1);
  }

  root.className = 'fm';
  root.innerHTML = `<p class="hint block" role="status" data-loading>Загружаем меню…</p>
    <div class="fm-grid" hidden>
      <section class="fm-menu">
        <div class="fm-title"><h2 class="divider">Меню</h2>${history}</div>
        <div class="fm-error" data-cart-sync role="alert" hidden></div>
        <div class="fm-points" role="group" aria-label="Точка питания" hidden></div>
        <div class="fm-tools">
          <div class="fm-groups"></div>
          <button class="btn fm-filter" aria-label="Фильтры меню" title="Фильтры меню" data-act="filter">
            <svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="M3 5h18M6 12h12M9 19h6"/></svg>
          </button>
        </div>
        <div class="fm-filters" hidden></div>
        <div class="fm-list"></div>
        <div class="fm-dock" hidden><button class="btn primary" data-act="cart"></button></div>
      </section>
      <section class="fm-cart">
        <div class="fm-title"><h2 class="divider">Корзина</h2>${history}</div>
        <div class="fm-error" data-cart-sync role="alert" hidden></div>
        <button data-act="menu" class="link fm-return">${icon('back')} В меню</button>
        <div class="fm-box"></div>
      </section>
    </div>`;

  function drawSyncStatus(id) {
    if (closed || !remote || id !== point) return;
    const error = remote.error(point);
    for (const el of root.querySelectorAll('[data-cart-sync]')) {
      el.hidden = !error;
      if (!error) continue;
      const reload = [401, 403, 409].includes(error.status);
      el.innerHTML = esc(error.message) + (reload
        ? ' <button class="link" data-act="reload-cart">Обновить страницу</button>'
        : ' <button class="link" data-act="retry-save">Повторить сохранение</button>');
    }
  }

  function qty(id, name, amount, available = true) {
    const attrs = `data-id="${esc(id)}"`;
    const add = `<button ${attrs} data-act="plus" aria-label="Добавить ${esc(name)}"
      ${amount >= 20 || !available ? 'disabled' : ''}>+</button>`;
    if (!amount) return `<div class="fm-qty fm-add">${add}</div>`;
    return `<div class="fm-qty"><button ${attrs} data-act="minus" aria-label="Убрать ${esc(name)}">−</button>
      <span>${amount}</span>${add}</div>`;
  }

  function drawPoints() {
    const bar = $('.fm-points');
    bar.hidden = points.length < 2;
    morph(bar, points.map(p => {
      const [, title, building] = p.name.match(/^(.+?) \(корпус ([^()]+)\)$/i) || [];
      const floor = floorLabel(p.floors);
      const detail = building ? `Корпус ${building} / ${floor.toLowerCase()}` : floor;
      return `<button data-act="point" data-value="${esc(p.id)}" aria-pressed="${p.id === point}">
        <strong>${esc(title || p.name)}</strong><small>${esc(detail)}</small></button>`;
    }).join(''));
  }

  function drawGroups() {
    const present = new Set(menuItems().map(d => d.category));
    if (group && !present.has(group)) group = '';
    morph($('.fm-groups'), switcher('group', group,
      [['', 'Все'], ...groups.filter(g => present.has(g)).map(g => [g, categories[g]])]));
  }

  function nothing() {
    const place = current();
    if (place && firstFloor && !place.floors.includes(1))
      return `<p class="hint block">${esc(place.name)} выдаёт заказы только на этаже -1, а у вас включена выдача
        только на 1-м этаже. <button class="link" data-act="reset">Показать всё меню</button></p>`;
    return `<p class="hint block">Подходящих блюд нет.
      <button class="link" data-act="reset">Показать всё меню</button></p>`;
  }

  function drawList() {
    $('.fm-filter').setAttribute('aria-pressed', Boolean(filtered()));
    const rows = [];
    const halls = pointCafes().length;
    for (const d of menuItems()) {
      if (group && group !== d.category) continue;
      const offers = eligible(d, cart, firstFloor, point);
      if (!offers.length) continue;
      const valid = offers.filter(o => o.available);
      const offer = valid[0] || offers[0];
      const prices = (valid.length ? valid : offers).map(o => o.price_rub);
      const price = (new Set(prices).size > 1 ? 'от ' : '') + rub(Math.min(...prices));
      const ingredients = [...new Set(offers.flatMap(o => o.allergens))].map(a => allergens[a] || a);
      const detail = [];
      if (valid.length) {
        if (valid.length < halls) detail.push(pickup(offer.cafe_id).title);
        if (offer.halal) detail.push('Халяль');
        if (ingredients.length) detail.push(ingredients.join(', ').toLocaleLowerCase('ru'));
        if (offer.left !== null && offer.left <= 5 && valid.length === 1) detail.push('Осталось ' + offer.left);
      } else detail.push(offer.reason || 'Недоступно');
      const subtitle = detail.join(' / ');
      const amount = line(d.dish_id)?.qty || 0;
      rows.push(`<article class="fm-dish${valid.length ? '' : ' fm-sold'}" data-key="${esc(d.dish_id)}">
        ${dishPhoto(d.dish_id, d.photo_url, d.category, apiBase)}
        <div class="fm-description"><h3>${esc(d.name)}</h3>
          ${d.description ? `<p class="fm-about">${esc(d.description)}</p>` : ''}
          ${subtitle ? `<p>${esc(subtitle[0].toLocaleUpperCase('ru') + subtitle.slice(1))}</p>` : ''}
          <strong>${price}</strong></div>
        <div class="fm-slot">${amount || valid.length ? qty(d.dish_id, d.name, amount, valid.length) : ''}</div>
      </article>`);
    }
    // Меняется только нажатое блюдо: фото и остальные строки остаются на месте.
    morph($('.fm-list'), rows.join('') || nothing());
  }

  function drawFilters() {
    $('.fm-filters').innerHTML = `<div class="fm-filter-list">
      ${checks('halal', 'Только халяль', cart.halal)}
      ${new Set(cafes.map(c => c.floor)).size > 1 ? checks('floor', 'Выдача только на 1-м этаже', firstFloor) : ''}
      </div>
      <p>Исключить из меню</p>
      <div class="fm-filter-list">${Object.entries(allergens).map(([id, name]) =>
        checks(id, name, cart.exclude.includes(id))).join('')}</div>
      <p class="hint">Фильтр учитывает указанные в меню аллергены. Уточните состав у сотрудника кафе.</p>
      <button class="link" data-act="reset">Сбросить фильтры</button>
      <div class="fm-consent" hidden><p>Сохранить в профиле этого корпуса выдачу только на 1-м этаже?</p>
        <button class="btn" data-act="consent">Сохранить</button>
        <button class="link" data-act="cancel-floor">Отмена</button>
      </div><p data-filter-error role="alert"></p>`;
  }

  function empty() {
    return `<div class="fm-empty"><strong>Корзина пуста</strong><p>Добавьте блюда из меню</p></div>
      <div class="fm-nearest"><h3>Ближайшая выдача</h3>
      ${pickupCafes().map(c => `<div class="fm-between">
        <div>${pickupLine(pickupPlace(c, campus.id))}</div>
        ${c.nearest_pickup ? `<time>${time(c.nearest_pickup.from)}-${time(c.nearest_pickup.to)}</time>` :
          `<small>${!c.open ? 'Закрыто' : !c.accepting ? 'Пауза' : 'Нет мест'}</small>`}
        </div>`).join('')}</div>`;
  }

  // Поле времени живёт, пока открыт режим «Ко времени»: меняются только варианты и выбранное время,
  // поэтому открытый список и фокус не пропадают при каждом пересчёте.
  function schedule() {
    const choices = pickupSchedule(times, quote?.available_slots || []);
    // Перемены видны сразу, до прихода расписания: строка не появляется с опозданием и не сдвигает корзину.
    const pauses = breaks.filter(b => choices.some(c => (!quote || !c.disabled) && c.iso === new Date(b.starts_at).toISOString()));
    return `<div class="fm-schedule"><div data-island="wanted"><select name="wanted" aria-label="Время выдачи"></select></div>
      ${pauses.length ? `<div class="fm-pauses">Перемены ${pauses.map(b => `<button class="link"
        data-act="pause" data-value="${new Date(b.starts_at).toISOString()}">${time(b.starts_at)}</button>`).join('')}</div>` : ''}
      ${checks('earlier', 'Можно раньше', cart.earlier)}</div>`;
  }

  function fillSchedule() {
    const select = $('.fm-schedule select');
    if (!select) return;
    const slots = pickupSchedule(times, quote?.available_slots || []).map(({ iso, disabled }) => {
      const pause = breaks.find(b => timestamp(b.starts_at) === timestamp(iso));
      const interval = time(iso) + '-' + time(timestamp(iso) + 300000);
      const note = disabled && quote ? 'Недоступно' : pause ? 'После ' + Number(pause.after_pair) + '-й пары' : '';
      return [iso, interval + (note ? ' - ' + note : ''), disabled, interval, note];
    });
    const options = [['', 'Выберите время выдачи', false, '', ''], ...slots];
    const signature = JSON.stringify(options);
    if (select.signature !== signature) {
      select.signature = signature;
      select.replaceChildren(...options.map(([value, label, disabled, title, hint]) => {
        const option = new Option(label, value);
        option.disabled = disabled;
        if (title) option.dataset.title = title;
        if (hint) option.dataset.note = hint;
        return option;
      }));
    }
    select.disabled = !quote && !quoteError;
    select.value = cart.wanted || '';
    orderSelect(select);
  }

  function drawCart() {
    const hours = closedNotice(serverNow(), pickupCafes());
    const total = cart.items.reduce((n, i) => n + i.qty, 0);
    const retry = pending && !busy;
    for (const el of root.querySelectorAll('.fm-points, .fm-tools, .fm-filters, .fm-list')) el.inert = Boolean(retry);
    $('.fm-dock').hidden = !total;
    $('.fm-dock button').textContent = 'Корзина / ' + total + (option() ? ' - ' + rub(option().total_rub) : '');
    if (!total) {
      morph($('.fm-box'), hours
        ? `<div class="fm-empty"><strong>Корзина пуста</strong><p>${esc(hours)}</p></div>`
        : empty());
      root.classList.remove('fm-in-cart');
      return;
    }
    if (retry) {
      morph($('.fm-box'), `<p class="fm-error" role="alert">Ответ на оформление не получен.</p>
        <p class="fm-info">Проверьте «Мои заказы» или повторите отправку. Второй заказ не появится.</p>
        <div>${cart.items.map(i => esc(i.name) + ' × ' + i.qty).join(', ')}</div>
        <p>${esc(pickup(pending.body.cafe_id).title)} / ${time(pending.body.pickup_from)} / ${rub(pending.body.shown_total_rub)}</p>
        <button class="btn primary block" data-act="place">Повторить отправку</button>
        <button class="link block" data-act="discard">Вернуться к редактированию</button>`);
      return;
    }
    const selected = option();
    const unavailable = hours && !selected;
    const lines = cart.items.map(i => {
      const problem = quote?.blocking_items.find(b => b.item === i.dish_id);
      const price = selected?.items.find(q => q.dish_id === i.dish_id)?.price_rub;
      // Строка суммы есть всегда: пока время не выбрано или идёт расчёт, позиции не меняют высоту.
      return `<div class="fm-between fm-line" data-key="${esc(i.dish_id)}"><div>${esc(dish(i.dish_id)?.name || i.name)}
        <small class="fm-sum">${price ? rub(price * i.qty) : ''}</small>
        ${problem ? `<small class="fm-error">${esc(problem.reason)}</small>` : ''}</div>
        ${qty(i.dish_id, i.name, i.qty, !problem && dish(i.dish_id)?.available)}</div>`;
    }).join('');
    // Пока идёт пересчёт, прежние варианты остаются на месте и чуть бледнеют, кнопка ждёт новый расчёт.
    morph($('.fm-box'), `${note ? `<p class="fm-info" role="status">${esc(note)}</p>` : ''}
      <div class="fm-lines">${lines}</div>
      ${unavailable ? '' : switcher('mode', cart.mode, [['asap', 'Ближайшее'], ['scheduled', 'Ко времени']])}
      ${!unavailable && cart.mode === 'scheduled' ? schedule() : ''}
      <div class="fm-offers" aria-live="polite" aria-busy="${stale}">${unavailable ? esc(hours) : optionsHTML(selected)}</div>
      <div class="fm-checkout" aria-busy="${stale}">
        <button class="btn primary" data-act="place" ${busy || (!pending && !selected) ? 'disabled' : ''}
          ${stale ? 'aria-disabled="true"' : ''}>
          ${busy ? 'Оформляем…' : selected ? 'Оформить за ' + rub(selected.total_rub) : 'Оформить заказ'}
        </button>
      </div>`);
    fillSchedule();
  }

  function optionsHTML(selected) {
    if (quoteError) return `<p class="fm-error">${esc(quoteError)}</p>
      <button data-act="recalc" class="link">Пересчитать</button>`;
    // «Ко времени» без выбранного интервала: вариантов выдачи нет и до расчёта, блок не мелькает подсказкой.
    if (!quote) return cart.mode === 'scheduled' && !cart.wanted ? '' : '<p class="hint">Подбираем время выдачи…</p>';
    if (cart.mode === 'scheduled' && !cart.wanted && !quote.blocking_items.length)
      return pickupSchedule(times, quote.available_slots || []).some(c => !c.disabled) ? '' :
        '<p class="hint">На сегодня свободных интервалов нет.</p>';
    if (!selected) return `<p class="fm-error">${quote.blocking_items.length ?
      'Измените состав корзины или фильтры.' : 'Нет доступной выдачи. Попробуйте другое время.'}</p>`;
    return `<h3>Где забрать</h3>${quote.options.map(o => `<label class="fm-pick">
      <input type="radio" name="pickup" value="${esc(o.cafe_id)}" ${selected === o ? 'checked' : ''}>
      <span>${pickupLine(pickup(o.cafe_id))}</span>
      <time>${time(o.pickup_from)}-${time(o.pickup_to)}</time></label>`).join('')}`;
  }

  function updateHistory() {
    for (const button of root.querySelectorAll('.fm-history')) {
      button.textContent = 'Мои заказы' + (active ? ' / ' + active : '');
    }
  }

  function updateSlots() {
    times = pickupTimes(serverNow(), pickupCafes());
    if (!times.includes(cart.wanted)) cart.wanted = null;
  }

  function calculate({ background = false } = {}) {
    clearTimeout(timer);
    const requested = ++version;
    if (!background) {
      // Прежний расчёт показываем до прихода нового. Расписание для «Ко времени» берём только из расчёта с ним.
      stale = Boolean(quote && cart.items.length && !pending && (cart.mode === 'asap' || quote.available_slots));
      if (!stale) quote = null;
      choice = null;
      quoteError = '';
      drawList();
      drawCart();
    }
    const scheduled = cart.mode === 'scheduled';
    if (!cart.items.length || pending) return;
    timer = setTimeout(async () => {
      try {
        // Пока время не выбрано, запрашиваем расписание без привязки к конкретному интервалу.
        const input = scheduled && !cart.wanted ? { ...cart, mode: 'asap' } : cart;
        const result = await api(scheduled ? '/quotes?schedule=true' : '/quotes',
          { body: quoteBody(input, requested, point) });
        if (closed || requested !== version || busy || result.cart_version !== requested) return;
        updateTime(result);
        quote = result;
        stale = false;
        choice = option()?.cafe_id;
        quoteError = '';
      } catch (error) {
        if (closed || requested !== version || busy) return;
        quote = null;
        stale = false;
        quoteError = error.message;
      }
      drawCart();
    }, background ? 0 : 200);
  }

  function changed() {
    note = '';
    save();
    calculate();
  }

  async function load(background = false) {
    clearTimeout(refresh);
    if (closed) return;
    if (!background) {
      loading = true;
      $('[data-loading]').textContent = 'Загружаем меню…';
    }
    try {
      if (background && (document.hidden || busy || pending || root.closest('[hidden], [inert]')
        || root.querySelector('select:focus, .order-select[aria-expanded=true]'))) return;
      const [menu, places, pauses, me, orders, recentPoint] = await Promise.all([
        ...['/menu', '/cafes', '/breaks', '/me', '/orders'].map(path => api(path)),
        !background && remote ? remote.load() : null,
      ]);
      if (closed || busy || pending) return;
      if (me.account !== account) {
        location.reload();
        return;
      }
      updateTime(menu);
      items = menu.items.sort(order);
      cafes = places.cafes;
      points = places.points || [];
      if (remote && !background) {
        const selected = point && remote.cart(point).items.length ? point : recentPoint || point;
        selectPoint(points.find(p => p.id === selected)?.id ?? points[0]?.id ?? null, false);
      } else if (!points.some(p => p.id === point)) selectPoint(points[0]?.id ?? null, false);
      breaks = pauses.breaks;
      firstFloor = me.floor1_only;
      active = orders.active;
      updateHistory();
      if (!background) {
        restorePending();
        const from = cafes.find(c => c.id === repeat?.cafe_id)?.point_id;
        if (!pending && repeat && from && from !== point) {
          selectPoint(from, false);
          restorePending();
        }
        if (!pending && repeat && (!cart.items.length || confirm('Заменить содержимое корзины блюдами из прошлого заказа?'))) {
          cart = repeatCart(repeat);
          note = 'Проверьте состав и время выдачи перед оформлением.';
          root.classList.add('fm-in-cart');
          save();
        }
        drawFilters();
        $('[data-loading]').hidden = true;
        $('.fm-grid').hidden = false;
        loading = false;
      }
      drawPoints();
      drawGroups();
      const previousTime = cart.wanted;
      updateSlots();
      if (!background || previousTime !== cart.wanted) {
        if (previousTime && previousTime !== cart.wanted) note = 'Выбранное время уже недоступно. Укажите другое.';
        calculate();
      } else {
        drawList();
        if (!cart.items.length || cart.mode === 'scheduled' && !cart.wanted) drawCart();
        calculate({ background: true });
      }
      if (!background) onReady?.();
    } catch (error) {
      if (closed) return;
      if (!background) {
        $('[data-loading]').innerHTML = `${esc(error.message)} <button class="link" data-act="retry">Повторить</button>
          / ${history}`;
        onReady?.();
      } else if (cart.items.length && !busy && !pending) {
        calculate({ background: true });
      }
    } finally {
      if (!closed && !loading) refresh = setTimeout(() => load(true), 30000);
    }
  }

  async function setFloor(value) {
    $('.fm-filters').inert = true;
    try {
      const me = await api('/me', { method: 'PATCH', body: { floor1_only: value, consent: value } });
      if (closed) return;
      firstFloor = me.floor1_only;
      drawFilters();
      updateSlots();
      changed();
    } catch (error) {
      drawFilters();
      $('[data-filter-error]').textContent = error.message;
    } finally { $('.fm-filters').inert = false; }
  }

  async function checkout() {
    if (busy || stale) return;
    if (!pending) {
      const chosen = option();
      if (!chosen) return;
      if (remote) {
        busy = true;
        $('.fm-grid').inert = true;
        await remote.wait(point);
        if (closed) return;
        busy = false;
        $('.fm-grid').inert = false;
        if (remote.error(point)) return;
      }
      if (serverNow() >= timestamp(quote.valid_until)) {
        note = 'Время выдачи обновилось. Проверьте заказ ещё раз.';
        return calculate();
      }
      rememberAttempt({
        idempotent: crypto.randomUUID(),
        revision: remote?.revision(point),
        body: { ...quoteBody(cart, quote.cart_version, point), cafe_id: chosen.cafe_id,
          pickup_from: chosen.pickup_from, shown_total_rub: chosen.total_rub },
        // Состав выбранного варианта: экран заказа сразу показывает позиции и сумму, без догрузки.
        lines: chosen.items.map(({ dish_id, name, qty, halal, price_rub }) =>
          ({ dish_id, name, qty, halal, price_rub, state: 'active' })),
      });
    }
    busy = true;
    ++version;
    drawCart();
    $('.fm-grid').inert = true;
    try {
      const attempt = pending;
      const order = await api('/orders', attempt);
      rememberAttempt(null);
      if (remote) {
        cart = emptyCart();
        save();
      }
      // Сохраняем билет и при смене корпуса, пока ответ был в пути.
      if (closed) {
        saveTicket(campus, order, account);
        try {
          if (storage?.getItem(key()) === JSON.stringify(cart)) storage.removeItem(key());
        } catch { /* Хранилище недоступно. */ }
        return;
      }
      if (!remote) {
        cart = emptyCart();
        save();
      }
      // Меню остаётся готовым к следующему заказу: «К меню» откроет его сразу, без загрузки.
      busy = false;
      quote = null;
      stale = false;
      choice = null;
      $('.fm-grid').inert = false;
      root.classList.remove('fm-in-cart');
      drawList();
      drawCart();
      ticket(order.items || !Array.isArray(attempt.lines) ? order : { ...order, items: attempt.lines });
    } catch (error) {
      if (error.status && error.status < 500) rememberAttempt(null);
      if (closed) return;
      quote = null;
      quoteError = error.message;
      busy = false;
      $('.fm-grid').inert = false;
      drawCart();
    }
  }

  // Двигаем только ленту, чтобы выбранная категория целиком помещалась у края.
  function revealGroup() {
    const rail = $('.fm-groups');
    const active = rail.querySelector('[aria-pressed=true]');
    if (!active || rail.scrollWidth <= rail.clientWidth) return;
    const bounds = rail.getBoundingClientRect();
    const button = active.getBoundingClientRect();
    if (button.left < bounds.left + 3) rail.scrollLeft += button.left - bounds.left - 3;
    else if (button.right > bounds.right - 3) rail.scrollLeft += button.right - bounds.right + 3;
  }

  function setGroup(value) {
    group = value;
    for (const btn of root.querySelectorAll('[data-act=group]'))
      btn.setAttribute('aria-pressed', btn.dataset.value === group);
    revealGroup();
    drawList();
  }

  function restorePending() {
    try {
      const previous = JSON.parse(storage?.getItem(pendingKey()) || 'null');
      if (previous?.idempotent && previous.body?.items?.length && cart.items.length &&
          (!remote || previous.revision === remote.revision(point)) &&
          Number.isFinite(timestamp(previous.body.pickup_from))) {
        pending = previous;
        root.classList.add('fm-in-cart');
      }
    } catch { /* Хранилище недоступно. */ }
  }

  // Переключение точки питания: своя корзина, своё меню и свои стойки выдачи.
  function selectPoint(id, redraw = true) {
    point = id;
    try { if (id) localStorage.setItem(pointKey, id); } catch { /* Выбор действует до перезагрузки. */ }
    if (remote) {
      cart = remote.cart(id);
      try {
        const exclude = JSON.parse(storage?.getItem(key() + ':exclude') || 'null');
        if (Array.isArray(exclude)) cart.exclude = Object.keys(allergens).filter(a => exclude.includes(a));
      } catch { /* Фильтр остаётся в памяти. */ }
      drawSyncStatus(id);
    } else cart = readCart(storage, key());
    quote = null;
    choice = null;
    pending = null;
    if (!redraw) return;
    note = '';
    restorePending();
    drawFilters();
    drawPoints();
    drawGroups();
    revealGroup();
    updateSlots();
    calculate();
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('button[data-act]');
    if (!button || busy) return;
    const { act, value, id } = button.dataset;
    if (act === 'retry') return load();
    if (act === 'retry-save') return save();
    if (act === 'reload-cart') return location.reload();
    if (act === 'history') return ticket();
    if (act === 'cart' || act === 'menu') {
      root.classList.toggle('fm-in-cart', act === 'cart');
      scrollRoot().scrollTop = 0;
      return;
    }
    if (act === 'group') return setGroup(value);
    if (act === 'point') return value !== point && selectPoint(value);
    if (act === 'place') return checkout();
    if (act === 'discard') {
      rememberAttempt(null);
      return changed();
    }
    if (act === 'filter') {
      $('.fm-filters').hidden = !$('.fm-filters').hidden;
      button.setAttribute('aria-expanded', !$('.fm-filters').hidden);
      return;
    }
    if (act === 'consent') return setFloor(true);
    if (act === 'cancel-floor') return drawFilters();
    if (act === 'reset') {
      cart.halal = false;
      cart.exclude = [];
      setGroup('');
      if (firstFloor) return setFloor(false);
      drawFilters();
    } else if (act === 'plus' || act === 'minus') {
      const item = line(id);
      if (item) {
        item.qty = Math.min(20, item.qty + (act === 'plus' ? 1 : -1));
        if (!item.qty) cart.items = cart.items.filter(i => i !== item);
      } else if (act === 'plus' && dish(id)) {
        cart.items.push({ dish_id: id, name: dish(id).name, qty: 1 });
      }
    } else if (act === 'mode') {
      cart.mode = value;
      updateSlots();
    } else if (act === 'pause') cart.wanted = value;
    else if (act !== 'recalc') return;
    changed();
  }, { signal: controller.signal });

  root.addEventListener('change', event => {
    const { name, value, checked } = event.target;
    if (name === 'pickup') {
      choice = value;
      return drawCart();
    }
    if (name === 'floor') {
      if (!checked) return setFloor(false);
      event.target.checked = false;
      $('.fm-consent').hidden = false;
      return;
    }
    if (name === 'wanted') cart.wanted = value || null;
    else if (name === 'earlier') cart.earlier = checked;
    else if (name === 'halal') cart.halal = checked;
    else if (Object.hasOwn(allergens, name)) {
      cart.exclude = checked ? [...cart.exclude, name] : cart.exclude.filter(id => id !== name);
    } else return;
    changed();
  }, { signal: controller.signal });

  load();
  const dispose = () => {
    closed = true;
    controller.abort();
    clearTimeout(timer);
    clearTimeout(refresh);
  };
  // Возврат из «Моих заказов»: меню уже на экране, данные тихо обновляются.
  dispose.resume = () => load(true);
  return dispose;
}
