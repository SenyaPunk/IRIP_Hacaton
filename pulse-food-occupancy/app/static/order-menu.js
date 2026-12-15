import { saveTicket } from './order-ticket.js?v=3';
import { liveStream } from './live.js';
import { orderSelect } from './order-select.js';
import { pickupPlace } from './food-labels.js';
import { serverClock, time, timestamp } from './moscow-time.js';
import { allergens, categories, closedNotice, dishPhoto, dishes, eligible, emptyCart, pickupSchedule, pickupTimes,
  quoteBody, readCart, repeatCart } from './order-cart.js?v=2';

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

export function renderMenu(root, { api, campus, account, escapeText, repeat, ticket }) {
  const esc = s => escapeText(s ?? '').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const apiBase = '/api/preorder/' + encodeURIComponent(campus.id) + '/api/v1';
  const base = 'pulse_order_cart:' + campus.id + ':' + account;
  const pointKey = 'pulse_order_point:' + campus.id;
  let storage, point = null;
  try {
    storage = sessionStorage;
    point = localStorage.getItem(pointKey);
  } catch { /* Можно заказать и без хранилища. */ }
  // У каждой точки питания своё меню, поэтому и корзина у каждой своя.
  const key = () => base + (point ? ':' + point : '');
  let cart = emptyCart();
  let items = [], cafes = [], points = [], breaks = [], times = [], firstFloor = false, group = '';
  let active = 0, quote, choice, quoteError = '', note = '', loading = true;
  const { now: serverNow, sync: updateTime } = serverClock();
  let version = 0, pending, busy = false, closed = false, timer, refresh;
  const controller = new AbortController();
  const $ = selector => root.querySelector(selector);
  const save = () => {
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

  root.className = 'fm';
  root.innerHTML = `<p class="hint block" role="status" data-loading>Загружаем меню…</p>
    <div class="fm-grid" hidden>
      <section class="fm-menu">
        <div class="fm-title"><h2 class="divider">Меню</h2>${history}</div>
        <div class="fm-points" role="group" aria-label="Точка питания" hidden></div>
        <p class="fm-hours hint"></p>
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
        <button data-act="menu" class="link fm-return">${icon('back')} В меню</button>
        <div class="fm-box"></div>
      </section>
    </div>`;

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
    bar.innerHTML = points.map(p => `<button data-act="point" data-value="${esc(p.id)}" aria-pressed="${p.id === point}">
      <strong>${esc(p.name)}</strong><small>${esc(floorLabel(p.floors))}</small></button>`).join('');
  }

  function drawGroups() {
    const present = new Set(menuItems().map(d => d.category));
    if (group && !present.has(group)) group = '';
    $('.fm-groups').innerHTML = switcher('group', group,
      [['', 'Все'], ...groups.filter(g => present.has(g)).map(g => [g, categories[g]])]);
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
    $('.fm-hours').textContent = closedNotice(serverNow(), pickupCafes());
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
      rows.push(`<article class="fm-dish${valid.length ? '' : ' fm-sold'}">
        ${dishPhoto(d.dish_id, d.photo_url, d.category, apiBase)}
        <div class="fm-description"><h3>${esc(d.name)}</h3>
          ${d.description ? `<p class="fm-about">${esc(d.description)}</p>` : ''}
          ${subtitle ? `<p>${esc(subtitle[0].toLocaleUpperCase('ru') + subtitle.slice(1))}</p>` : ''}
          <strong>${price}</strong></div>
        ${amount || valid.length ? qty(d.dish_id, d.name, amount, valid.length) : ''}
      </article>`);
    }
    $('.fm-list').innerHTML = rows.join('') || nothing();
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

  function empty(hours) {
    if (hours) return `<div class="fm-empty"><strong>Корзина пуста</strong><p>${esc(hours)}</p></div>`;
    return `<div class="fm-empty"><strong>Корзина пуста</strong><p>Добавьте блюда из меню</p></div>
      <div class="fm-nearest"><h3>Ближайшая выдача</h3>
      ${pickupCafes().map(c => `<div class="fm-between">
        <div>${pickupLine(pickupPlace(c, campus.id))}</div>
        ${c.nearest_pickup ? `<time>${time(c.nearest_pickup.from)}-${time(c.nearest_pickup.to)}</time>` :
          `<small>${!c.open ? 'Закрыто' : !c.accepting ? 'Пауза' : 'Нет мест'}</small>`}
        </div>`).join('')}</div>`;
  }

  function schedule() {
    const choices = pickupSchedule(times, quote?.available_slots || []);
    const slots = choices.map(({ iso, disabled }) => {
      const pause = breaks.find(b => timestamp(b.starts_at) === timestamp(iso));
      const interval = time(iso) + '-' + time(timestamp(iso) + 300000);
      const note = disabled && quote ? 'Недоступно' : pause ? 'После ' + Number(pause.after_pair) + '-й пары' : '';
      return `<option value="${iso}" ${cart.wanted === iso ? 'selected' : ''} ${disabled ? 'disabled' : ''}
        data-title="${interval}" data-note="${note}">${interval}${note ? ' - ' + note : ''}</option>`;
    });
    const pauses = breaks.filter(b => choices.some(c => !c.disabled && timestamp(c.iso) === timestamp(b.starts_at)));
    return `<div class="fm-schedule"><select name="wanted" aria-label="Время выдачи" ${!quote || !times.length ? 'disabled' : ''}>
      <option value="" ${!cart.wanted ? 'selected' : ''}>Выберите время выдачи</option>${slots.join('')}</select>
      ${pauses.length ? `<div class="fm-pauses">Перемены ${pauses.map(b => `<button class="link"
        data-act="pause" data-value="${new Date(timestamp(b.starts_at)).toISOString()}">${time(b.starts_at)}</button>`).join('')}</div>` : ''}
      ${checks('earlier', 'Можно раньше', cart.earlier)}</div>`;
  }

  function drawCart() {
    const total = cart.items.reduce((n, i) => n + i.qty, 0);
    const hours = closedNotice(serverNow(), pickupCafes());
    const retry = pending && !busy;
    for (const el of root.querySelectorAll('.fm-points, .fm-tools, .fm-filters, .fm-list')) el.inert = Boolean(retry);
    $('.fm-dock').hidden = !total;
    $('.fm-dock button').textContent = 'Корзина / ' + total + (option() ? ' - ' + rub(option().total_rub) : '');
    if (!total) {
      $('.fm-box').innerHTML = empty(hours);
      root.classList.remove('fm-in-cart');
      return;
    }
    if (retry) {
      $('.fm-box').innerHTML = `<p class="fm-error" role="alert">Ответ на оформление не получен.</p>
        <p class="fm-info">Проверьте «Мои заказы» или повторите отправку. Второй заказ не появится.</p>
        <div>${cart.items.map(i => esc(i.name) + ' × ' + i.qty).join(', ')}</div>
        <p>${esc(pickup(pending.body.cafe_id).title)} / ${time(pending.body.pickup_from)} / ${rub(pending.body.shown_total_rub)}</p>
        <button class="btn primary block" data-act="place">Повторить отправку</button>
        <button class="link block" data-act="discard">Вернуться к редактированию</button>`;
      return;
    }
    const selected = option();
    const lines = cart.items.map(i => {
      const problem = quote?.blocking_items.find(b => b.item === i.dish_id);
      const price = selected?.items.find(q => q.dish_id === i.dish_id)?.price_rub;
      return `<div class="fm-between fm-line"><div>${esc(dish(i.dish_id)?.name || i.name)}
        ${price ? `<small>${rub(price * i.qty)}</small>` : ''}
        ${problem ? `<small class="fm-error">${esc(problem.reason)}</small>` : ''}</div>
        ${qty(i.dish_id, i.name, i.qty, !problem && dish(i.dish_id)?.available)}</div>`;
    }).join('');
    $('.fm-box').innerHTML = `${note ? `<p class="fm-info" role="status">${esc(note)}</p>` : ''}
      <div class="fm-lines">${lines}</div>
      ${hours && !selected ? '' : switcher('mode', cart.mode, [['asap', 'Ближайшее'], ['scheduled', 'Ко времени']])}
      ${cart.mode === 'scheduled' && (!hours || selected) ? schedule() : ''}
      <div class="fm-offers" aria-live="polite">${hours && !selected ? esc(hours) : optionsHTML(selected)}</div>
      <div class="fm-checkout">
        <button class="btn primary" data-act="place" ${busy || (!pending && !selected) ? 'disabled' : ''}>
          ${busy ? 'Оформляем…' : selected ? 'Оформить за ' + rub(selected.total_rub) : 'Оформить заказ'}
        </button>
      </div>`;
    orderSelect($('.fm-schedule select'));
  }

  function optionsHTML(selected) {
    if (quoteError) return `<p class="fm-error">${esc(quoteError)}</p>
      <button data-act="recalc" class="link">Пересчитать</button>`;
    if (!quote) return '<p class="hint">Подбираем время выдачи…</p>';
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
      quote = null;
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
        choice = option()?.cafe_id;
        quoteError = '';
      } catch (error) {
        if (closed || requested !== version || busy) return;
        quote = null;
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
      if (background && (document.hidden || busy || pending || root.querySelector('select:focus, .order-select[aria-expanded=true]'))) return;
      const [menu, places, pauses, me, orders] = await Promise.all(
        ['/menu', '/cafes', '/breaks', '/me', '/orders'].map(path => api(path)));
      if (closed || busy || pending) return;
      if (me.account !== account) {
        location.reload();
        return;
      }
      updateTime(menu);
      items = menu.items.sort(order);
      cafes = places.cafes;
      points = places.points || [];
      // Сначала выбираем точку повтора, затем восстанавливаем именно её корзину и незавершённую отправку.
      const from = !background && repeat ? cafes.find(c => c.id === repeat.cafe_id)?.point_id : null;
      const target = points.find(p => p.id === (from || point))?.id ?? points[0]?.id ?? null;
      const pointChanged = point !== target;
      if (!background || pointChanged) selectPoint(target, false);
      breaks = pauses.breaks;
      const floorChanged = firstFloor !== me.floor1_only;
      firstFloor = me.floor1_only;
      active = orders.active;
      updateHistory();
      if (!background) {
        if (!pending && repeat && (!cart.items.length || confirm('Заменить содержимое корзины блюдами из прошлого заказа?'))) {
          cart = repeatCart(repeat);
          note = 'Проверьте состав и время выдачи перед оформлением.';
          root.classList.add('fm-in-cart');
          save();
        }
        $('[data-loading]').hidden = true;
        $('.fm-grid').hidden = false;
        loading = false;
      }
      if (!background || pointChanged || floorChanged) drawFilters();
      drawPoints();
      drawGroups();
      const previousTime = cart.wanted;
      updateSlots();
      if (!background || pointChanged || floorChanged || previousTime !== cart.wanted) {
        if (previousTime && previousTime !== cart.wanted) note = 'Выбранное время уже недоступно. Укажите другое.';
        calculate();
      } else {
        drawList();
        if (!cart.items.length || cart.mode === 'scheduled' && !cart.wanted) drawCart();
        calculate({ background: true });
      }
    } catch (error) {
      if (closed) return;
      if (!background) {
        $('[data-loading]').innerHTML = `${esc(error.message)} <button class="link" data-act="retry">Повторить</button>
          / ${history}`;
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
    if (busy) return;
    if (!pending) {
      const chosen = option();
      if (!chosen) return;
      if (serverNow() >= timestamp(quote.valid_until)) {
        note = 'Время выдачи обновилось. Проверьте заказ ещё раз.';
        return calculate();
      }
      rememberAttempt({
        idempotent: crypto.randomUUID(),
        body: { ...quoteBody(cart, quote.cart_version, point), cafe_id: chosen.cafe_id,
          pickup_from: chosen.pickup_from, shown_total_rub: chosen.total_rub },
      });
    }
    busy = true;
    ++version;
    drawCart();
    $('.fm-grid').inert = true;
    try {
      const order = await api('/orders', pending);
      rememberAttempt(null);
      // Сохраняем билет и при смене корпуса, пока ответ был в пути.
      if (closed) {
        saveTicket(campus, order, account);
        try {
          if (storage?.getItem(key()) === JSON.stringify(cart)) storage.removeItem(key());
        } catch { /* Хранилище недоступно. */ }
        return;
      }
      cart = emptyCart();
      save();
      ticket(order);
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

  function setGroup(value) {
    group = value;
    for (const btn of root.querySelectorAll('[data-act=group]'))
      btn.setAttribute('aria-pressed', btn.dataset.value === group);
    drawList();
  }

  function restorePending() {
    try {
      const previous = JSON.parse(storage?.getItem(pendingKey()) || 'null');
      if (previous?.idempotent && previous.body?.items?.length && cart.items.length &&
          Number.isFinite(timestamp(previous.body.pickup_from))) {
        pending = previous;
        root.classList.add('fm-in-cart');
      }
    } catch { /* Хранилище недоступно. */ }
  }

  // Переключение точки питания: своя корзина, своё меню и свои места выдачи.
  function selectPoint(id, redraw = true) {
    point = id;
    try { if (id) localStorage.setItem(pointKey, id); } catch { /* Выбор действует до перезагрузки. */ }
    cart = readCart(storage, key());
    group = '';
    note = '';
    pending = null;
    restorePending();
    if (!redraw) return;
    drawFilters();
    drawPoints();
    drawGroups();
    updateSlots();
    calculate();
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('button[data-act]');
    if (!button || busy) return;
    const { act, value, id } = button.dataset;
    if (act === 'retry') return load();
    if (act === 'history') return ticket();
    if (act === 'cart' || act === 'menu') {
      root.classList.toggle('fm-in-cart', act === 'cart');
      window.scrollTo(0, 0);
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

  // При смене времени в другой вкладке пересчитываем выдачу, не меняя корзину.
  const reloadClock = () => {
    if (!document.hidden && !loading && !closed) load(true);
  };
  document.addEventListener('visibilitychange', reloadClock, { signal: controller.signal });
  liveStream(apiBase + '/me/stream', {
    signal: controller.signal,
    onEvent: ({ kind }) => { if (kind === 'clock') reloadClock(); },
  });
  load();
  return () => {
    closed = true;
    controller.abort();
    clearTimeout(timer);
    clearTimeout(refresh);
  };
}
