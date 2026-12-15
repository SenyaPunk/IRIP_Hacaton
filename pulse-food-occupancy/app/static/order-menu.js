import { saveTicket } from './order-ticket.js';
import { allergens, categories, category, dishes, eligible, emptyCart, pickupSchedule, pickupTimes,
  quoteBody, readCart, repeatCart } from './order-cart.js';

const clock = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Moscow' });
const time = iso => clock.format(new Date(iso));
const rub = n => Number(n).toLocaleString('ru-RU') + ' ₽';
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"/></svg>`;
const counter = c => `Стойка ${c.counter} · этаж ${String(c.floor).replace('-', '−')}`;
const history = '<button class="link fm-history" data-act="history">Мои заказы</button>';
const checks = (name, label, active) =>
  `<label class="fm-check"><input type="checkbox" name="${name}" ${active ? 'checked' : ''}>${label}</label>`;
const switcher = (action, current, options) => `<div class="segmented">
  ${options.map(([value, name]) => `<button data-act="${action}" data-value="${value}"
    aria-pressed="${current === value}">${name}</button>`).join('')}</div>`;

function photo(id) {
  const pos = dishes.indexOf(id);
  if (pos < 0) return '';
  return `<span class="fm-photo" aria-hidden="true" style="--dx:${pos % 5 * 25}%;--dy:${pos >= 5 ? 100 : 0}%"></span>`;
}

export function renderMenu(root, { api, campus, account, escapeText, repeat, ticket }) {
  const esc = s => escapeText(s ?? '').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const key = 'pulse_order_cart:' + campus.id + ':' + account;
  let storage;
  try { storage = sessionStorage; } catch { /* Можно заказать и без хранилища. */ }
  let cart = readCart(storage, key);
  let items = [], cafes = [], breaks = [], times = [], firstFloor = false, group = 0;
  let active = 0, quote, choice, quoteError = '', note = '', loading = true;
  let serverNow = Date.now, version = 0, pending, busy = false, closed = false, timer, refresh;
  const controller = new AbortController();
  const $ = selector => root.querySelector(selector);
  const save = () => {
    try { storage?.setItem(key, JSON.stringify(cart)); } catch { /* Без sessionStorage. */ }
  };
  // Пока подтверждение не пришло, повторяем только исходный запрос с тем же ключом.
  const pendingKey = key + ':submit';
  function rememberAttempt(attempt) {
    try {
      if (attempt) storage?.setItem(pendingKey, JSON.stringify(attempt));
      else if (pending?.idempotent === JSON.parse(storage?.getItem(pendingKey) || 'null')?.idempotent)
        storage?.removeItem(pendingKey);
    } catch { /* Сохраняем в памяти до выхода из раздела. */ }
    pending = attempt;
  }
  const cafeName = id => cafes.find(c => c.id === id)?.name || 'Точка выдачи';
  const dish = id => items.find(d => d.dish_id === id);
  const line = id => cart.items.find(i => i.dish_id === id);
  const filtered = () => cart.halal || firstFloor || cart.exclude.length;
  const option = () => cart.mode === 'scheduled' && !cart.wanted ? null :
    quote?.options.find(o => o.cafe_id === choice) || quote?.options[0];
  const pickupCafes = () => cafes.filter(c => !firstFloor || c.floor === 1);

  function updateTime(result) {
    const start = Date.parse(result.server_now), stamp = performance.now();
    serverNow = () => start + (performance.now() - stamp) * (result.clock_speed ?? 1);
  }

  root.className = 'fm';
  root.innerHTML = `<p class="hint block" role="status" data-loading>Загружаем меню…</p>
    <div class="fm-grid" hidden>
      <section class="fm-menu">
        <div class="fm-title"><h2 class="divider">Меню</h2>${history}</div>
        <div class="fm-tools">
          ${switcher('group', group, categories.map((name, i) => [i, name]))}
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

  function drawList() {
    $('.fm-filter').setAttribute('aria-pressed', Boolean(filtered()));
    const rows = [];
    for (const d of items) {
      if (group && group !== category(d.dish_id)) continue;
      const offers = eligible(d, cart, firstFloor);
      if (!offers.length) continue;
      const valid = offers.filter(o => o.available);
      const offer = valid[0] || offers[0];
      const prices = (valid.length ? valid : offers).map(o => o.price_rub);
      const price = (new Set(prices).size > 1 ? 'от ' : '') + rub(Math.min(...prices));
      const ingredients = [...new Set(offers.flatMap(o => o.allergens))].map(a => allergens[a] || a);
      const detail = [];
      if (valid.length) {
        if (valid.length < cafes.length) detail.push(cafeName(offer.cafe_id));
        if (offer.halal) detail.push('Халяль');
        if (ingredients.length) detail.push(ingredients.join(', ').toLocaleLowerCase('ru'));
        if (offer.left !== null && offer.left <= 5 && valid.length === 1) detail.push('Осталось ' + offer.left);
      } else detail.push(offer.reason || 'Недоступно');
      const subtitle = detail.join(' · ');
      const amount = line(d.dish_id)?.qty || 0;
      rows.push(`<article class="fm-dish${valid.length ? '' : ' fm-sold'}">${photo(d.dish_id)}
        <div class="fm-description"><h3>${esc(d.name)}</h3>
          ${subtitle ? `<p>${esc(subtitle[0].toLocaleUpperCase('ru') + subtitle.slice(1))}</p>` : ''}
          <strong>${price}</strong></div>
        ${amount || valid.length ? qty(d.dish_id, d.name, amount, valid.length) : ''}
      </article>`);
    }
    $('.fm-list').innerHTML = rows.join('') || `<p class="hint block">Подходящих блюд нет.
      <button class="link" data-act="reset">Показать всё меню</button></p>`;
  }

  function drawFilters() {
    $('.fm-filters').innerHTML = `<div class="fm-filter-list">
      ${checks('halal', 'Только халяль', cart.halal)}
      ${cafes.length > 1 ? checks('floor', 'Выдача только на 1-м этаже', firstFloor) : ''}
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
        <div>${esc(c.name)}<small>${esc(counter(c))}</small></div>
        ${c.nearest_pickup ? `<time>${time(c.nearest_pickup.from)}–${time(c.nearest_pickup.to)}</time>` :
          `<small>${!c.open ? 'Закрыто' : !c.accepting ? 'Пауза' : 'Нет мест'}</small>`}
        </div>`).join('')}</div>`;
  }

  function schedule() {
    const choices = pickupSchedule(times, quote?.available_slots || []);
    const slots = choices.map(({ iso, disabled }) => {
      const pause = breaks.find(b => Date.parse(b.starts_at) === Date.parse(iso));
      return `<option value="${iso}" ${cart.wanted === iso ? 'selected' : ''} ${disabled ? 'disabled' : ''}>
        ${time(iso)}–${time(Date.parse(iso) + 300000)}${pause ? ' · перемена после ' + pause.after_pair + '-й пары' : ''}
        ${disabled && quote ? ' · недоступно' : ''}</option>`;
    });
    const pauses = breaks.filter(b => choices.some(c => !c.disabled && c.iso === new Date(b.starts_at).toISOString()));
    return `<div class="fm-schedule"><select name="wanted" aria-label="Время выдачи" ${!quote && !quoteError ? 'disabled' : ''}>
      <option value="" ${!cart.wanted ? 'selected' : ''}>Выберите время выдачи</option>${slots.join('')}</select>
      ${pauses.length ? `<div class="fm-pauses">Перемены ${pauses.map(b => `<button class="link"
        data-act="pause" data-value="${new Date(b.starts_at).toISOString()}">${time(b.starts_at)}</button>`).join('')}</div>` : ''}
      ${checks('earlier', 'Можно раньше', cart.earlier)}</div>`;
  }

  function drawCart() {
    const total = cart.items.reduce((n, i) => n + i.qty, 0);
    const retry = pending && !busy;
    for (const el of root.querySelectorAll('.fm-tools, .fm-filters, .fm-list')) el.inert = Boolean(retry);
    $('.fm-dock').hidden = !total;
    $('.fm-dock button').textContent = 'Корзина · ' + total + (option() ? '  —  ' + rub(option().total_rub) : '');
    if (!total) {
      $('.fm-box').innerHTML = empty();
      root.classList.remove('fm-in-cart');
      return;
    }
    if (retry) {
      $('.fm-box').innerHTML = `<p class="fm-error" role="alert">Ответ на оформление не получен.</p>
        <p class="fm-info">Проверьте «Мои заказы» или повторите отправку. Второй заказ не появится.</p>
        <div>${cart.items.map(i => esc(i.name) + ' × ' + i.qty).join(', ')}</div>
        <p>${esc(cafeName(pending.body.cafe_id))} · ${time(pending.body.pickup_from)} · ${rub(pending.body.shown_total_rub)}</p>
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
      ${switcher('dine', cart.dine, [['takeaway', 'С собой'], ['dine_in', 'В зале']])}
      ${switcher('mode', cart.mode, [['asap', 'Ближайшее'], ['scheduled', 'Ко времени']])}
      ${cart.mode === 'scheduled' ? schedule() : ''}
      <div class="fm-offers" aria-live="polite">${optionsHTML(selected)}</div>
      <div class="fm-checkout">
        <button class="btn primary" data-act="place" ${busy || (!pending && !selected) ? 'disabled' : ''}>
          ${busy ? 'Оформляем…' : selected ? 'Оформить за ' + rub(selected.total_rub) : 'Оформить заказ'}
        </button>
      </div>`;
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
      <span>${esc(cafeName(o.cafe_id))}<small>${esc(counter(o))}${o.hall_crowded ? ' · В зале людно' : ''}</small></span>
      <time>${time(o.pickup_from)}–${time(o.pickup_to)}</time></label>`).join('')}`;
  }

  function updateHistory() {
    for (const button of root.querySelectorAll('.fm-history')) {
      button.textContent = 'Мои заказы' + (active ? ' · ' + active : '');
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
          { body: quoteBody(input, requested) });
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
      if (background && (document.hidden || busy || pending || root.querySelector('select:focus'))) return;
      const [menu, points, pauses, me, orders] = await Promise.all(
        ['/menu', '/cafes', '/breaks', '/me', '/orders'].map(path => api(path)));
      if (closed || busy || pending) return;
      if (me.account !== account) {
        location.reload();
        return;
      }
      updateTime(menu);
      items = menu.items.sort((a, b) => dishes.indexOf(a.dish_id) - dishes.indexOf(b.dish_id));
      cafes = points.cafes;
      breaks = pauses.breaks;
      firstFloor = me.floor1_only;
      active = orders.active;
      updateHistory();
      if (!background) {
        try {
          const previous = JSON.parse(storage?.getItem(pendingKey) || 'null');
          if (previous?.idempotent && previous.body?.items?.length && cart.items.length &&
              Number.isFinite(Date.parse(previous.body.pickup_from))) {
            pending = previous;
            root.classList.add('fm-in-cart');
          }
        } catch { /* Хранилище недоступно. */ }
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
    } catch (error) {
      if (closed) return;
      if (!background) {
        $('[data-loading]').innerHTML = `${esc(error.message)} <button class="link" data-act="retry">Повторить</button>
          · ${history}`;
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
      if (serverNow() >= Date.parse(quote.valid_until)) {
        note = 'Время выдачи обновилось. Проверьте заказ ещё раз.';
        return calculate();
      }
      rememberAttempt({
        idempotent: crypto.randomUUID(),
        body: { ...quoteBody(cart, quote.cart_version), cafe_id: chosen.cafe_id,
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
          if (storage?.getItem(key) === JSON.stringify(cart)) storage.removeItem(key);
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
      btn.setAttribute('aria-pressed', Number(btn.dataset.value) === group);
    drawList();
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
    if (act === 'group') return setGroup(Number(value));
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
      setGroup(0);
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
    } else if (act === 'dine') cart.dine = value;
    else if (act === 'mode') {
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
  return () => {
    closed = true;
    controller.abort();
    clearTimeout(timer);
    clearTimeout(refresh);
  };
}
