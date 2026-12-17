// Экран оператора. Права на каждое действие, сроки и переходы проверяет API.
import { liveStream } from './live.js';
import { cameraAvailable, cameraError, listCameras, scanQr } from './qr-scan.js';
import { beep, shiftStarted, startShift } from './staff-shift.js';
import { allergens as allergenNames, categories as categoryNames, dishPhoto } from './order-cart.js?v=4';
import { foodText, pickupPlace } from './food-labels.js';
import { morph } from './morph.js';
import { orderSelect } from './order-select.js?v=2';

const sections = {
  kitchen: 'Кухня', pickup: 'Выдача', board: 'Табло', menu: 'Меню',
  admin: 'Заказы', load: 'Нагрузка', demo: 'Демо',
};
const roles = { kitchen: 'cook', menu: 'cook', pickup: 'cashier', admin: 'admin', board: 'cook' };
// Поток событий для живого обновления: кухня и выдача - своего кафе, нагрузка - всего корпуса.
const streams = { kitchen: '/kitchen/stream', pickup: '/kitchen/stream', board: '/kitchen/stream',
  admin: '/kitchen/stream', load: '/admin/load/stream' };
const kinds = { cook: 'Готовят по заказу', stock: 'Готовое с витрины' };
const states = {
  awaiting_payment: 'Ждёт оплаты', paid: 'Принят', awaiting_decision: 'Ждёт решения',
  cooking: 'Готовится', ready: 'Готов', issued: 'Выдан', expired: 'Не оплачен',
  cancelled: 'Отменён', not_picked_up: 'Не забран',
};
const tasks = {
  refund_failed: 'Банк отклонил возврат', extra_payment: 'Повторный платёж', misissued: 'Ошибка выдачи',
};
const refunds = { pending: 'в обработке', succeeded: 'проведён', canceled: 'отклонён банком' };
const timeFormat = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Moscow', hour: '2-digit', minute: '2-digit' });
const time = iso => timeFormat.format(new Date(iso));
const interval = o => time(o.pickup_from) + '-' + time(o.pickup_to);
const rub = n => Number(n).toLocaleString('ru-RU') + ' ₽';
const enc = encodeURIComponent;

export function renderStaffOrders(root, { api, campus, escapeText, testTools, token, onReady }) {
  const esc = s => escapeText(s ?? '').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const btn = (label, action, value = '', cls = 'btn', disabled = false) =>
    `<button type="button" class="${cls}" data-op="${action}" data-value="${esc(value)}" ${disabled ? 'disabled' : ''}>${esc(label)}</button>`;
  const link = (label, action, value) => btn(label, action, value, 'link');
  const heading = label => `<h2 class="divider">${esc(label)}</h2>`;
  const pickupTitle = cafe => pickupPlace(cafe, campus.id).title;
  const note = text => `<p class="hint">${esc(foodText(text))}</p>`;
  // data-key: при обновлении строка остаётся тем же элементом, меняется только её содержимое.
  const row = (content, actions, key) =>
    `<div class="os-row"${key ? ` data-key="${esc(key)}"` : ''}><div>${content}</div><div class="os-actions">${actions}</div></div>`;
  const numberInput = '<input name="number" inputmode="numeric" pattern="[1-9][0-9]*" maxlength="9" placeholder="№ заказа" aria-label="Номер заказа" required>';
  const person = 'service-admin';
  const apiBase = '/api/preorder/' + enc(campus.id) + '/api/v1';
  const page = document.createElement('div');
  page.className = 'os-staff';
  page.innerHTML = `
    <div class="os-controls">
      <span class="os-cafe"><select aria-label="Кафе" data-cafe disabled><option>Загружаем кафе…</option></select></span>
      <time class="os-time" aria-label="Время сервиса"></time>
      <span class="os-live" title="Экран обновляется сразу после каждого изменения">● В эфире</span>
      ${shiftStarted() ? '<span class="os-shift">Смена идёт</span>' : btn('Начать смену', 'shift', '', 'btn')}
      ${btn('Обновить', 'refresh', '', 'link')}
    </div>
    <div class="os-tabs" role="group" aria-label="Рабочее место">
      ${Object.entries(sections).filter(([id]) => id !== 'demo' || testTools).map(([v, title]) => btn(title, 'section', v, 'os-tab')).join('')}
    </div>
    <div class="os-content"></div>
    <div class="os-toast"><p class="os-message" role="status"></p></div>
    <dialog aria-labelledby="os-title"><form></form></dialog>`;
  root.replaceChildren(page);
  const el = selector => page.querySelector(selector);
  const select = el('[data-cafe]'), content = el('.os-content'), message = el('.os-message');
  const dialog = el('dialog'), promptForm = el('dialog form');
  const scope = new AbortController();
  const { signal } = scope;
  let section = 'kitchen', cafe, data, account, ticket, found, clockDay, cafes = [];
  let version = 0, loading = false, busy = false, messageTimeout, liveOff, prefetchTimer, ready = false;
  let pending, stream, live = false, liveTimer, seen = null, scanner = null, preview = null;
  // Последний вид каждого раздела: при переключении вкладок он появляется сразу, данные подтягиваются следом.
  const shown = new Map();
  orderSelect(select);
  // Сообщение всплывает поверх экрана и не сдвигает его. Повторное нажатие просто продлевает показ.
  function notify(text, error = false) {
    clearTimeout(messageTimeout);
    if (!text) {
      message.classList.remove('os-shown');
      return;
    }
    message.textContent = text;
    message.classList.toggle('os-error', error);
    message.classList.add('os-shown');
    if (!error) messageTimeout = setTimeout(() => message.classList.remove('os-shown'), 5000);
  }
  function updateClock(res) {
    if (!res.server_now) return;
    clockDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Moscow' }).format(new Date(res.server_now));
    el('.os-time').textContent = time(res.server_now) + ' МСК' + (res.clock_speed > 1 ? ' ×' + res.clock_speed : '');
  }

  // Кассир видит только результат последней успешной проверки кода. Поля ввода
  // и найденный заказ не пересоздаются при обновлении очереди.
  function pickupForm() {
    const camera = cameraAvailable();
    return `<div class="os-split">
      <section>${heading('Проверка заказа')}
        <form data-form="manual" autocomplete="off" class="os-inline">
          ${numberInput}
          <input name="short_code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="Код из 6 цифр" aria-label="Код из 6 цифр" required>
          <button class="btn primary">Найти</button>
        </form>
        <form data-form="qr" autocomplete="off" class="os-inline">
          <input name="code" maxlength="64" required spellcheck="false" placeholder="Сканируйте QR-код" aria-label="Сканер QR">
          <button class="btn">Проверить</button>
        </form>
        ${camera ? `<button type="button" class="btn os-camera" data-op="camera" data-value="">
          <svg class="icon" aria-hidden="true"><use href="/static/icons.svg#scan"></use></svg>Сканировать камерой</button>` :
          note('Камера доступна по адресу localhost или https. Введите номер заказа и код.')}
        <div data-result></div>
      </section>
      <section>${heading('Заказы на выдачу')}<div data-list></div></section>
    </div>`;
  }
  function scanResult(card) {
    return `<article class="os-card">
      <h3>${esc(foodText(card.headline))}</h3>
      <strong class="os-success">${esc(foodText(card.where))}</strong>
      ${card.misissued ? '<p class="os-error">Ранее выдан по ошибке. Проверьте пакет.</p>' : ''}
      ${note((card.early ? 'Выдача раньше срока' : 'Выдача') + ' ' + interval(card))}
      ${card.items.map(i => `<div>${esc(i.name)} × ${i.qty}${i.note ? note(i.note) : ''}</div>`).join('')}
      <div class="os-actions">${btn('Выдать № ' + card.number, 'issue', card.order_id, 'btn primary')}${btn('Отмена', 'discard')}</div>
    </article>`;
  }
  function pickupQueue(queue) {
    return queue.tasks.map(t => row(esc(foodText(t.text)), btn('Убрал', 'clear', t.shelf_code), 's' + t.shelf_code)).join('') +
      (queue.orders.map(o => row(
        `<strong>№ ${o.number}</strong> / ${interval(o)}${note(o.shelf_code ? 'Ячейка ' + o.shelf_code : o.dine === 'dine_in' ? 'В зале' : 'На вынос')}
         ${o.misissued ? '<p class="os-error">Ошибка выдачи</p>' : ''}`,
        `<span class="${o.status === 'ready' ? 'os-success' : ''}">${states[o.status]}</span>`, 'o' + o.order_id
      )).join('') || note('Нет заказов на выдачу.'));
  }

  function kitchenCard(o, now) {
    const id = o.order_id;
    const inHall = o.dine === 'dine_in';
    const editable = o.status === 'paid' || o.status === 'cooking';
    const items = o.items.map(i => {
      const flags = [i.halal && 'халяль', i.kind === 'stock' && (i.set_aside ? 'отложено' : 'витрина')].filter(Boolean);
      const text = `${esc(i.name)} × ${i.qty}${flags.length ? note(flags.join(', ')) : ''}`;
      return row(i.state === 'active' ? text : `<s>${text}</s>`,
        editable && !o.question && i.state === 'active' ? link('Не хватает', 'shortage', id + '/' + i.item_id) : '');
    }).join('');
    const actions = [];
    if (o.status === 'paid') actions.push(btn('Начать', 'start', id, 'btn primary'));
    if (o.status === 'cooking') {
      actions.push(btn('Готово', 'ready', id, 'btn primary', Boolean(o.question) || (!inHall && !o.shelf_code)));
      actions.push(btn('Опаздываем', 'delay', id));
    }
    if (o.status === 'ready' && Date.parse(now) - Date.parse(o.ready_at) < 120000) {
      actions.push(btn('Отменить «Готово»', 'unready', id));
    }
    if (o.shelf_code) actions.push(link('Сменить ячейку', 'shelf', id));
    return `<article class="os-card" data-key="o${id}">
      <header><h3>№ ${o.number}</h3><span>${interval(o)}</span><span class="hint">${inHall ? 'В зале' : 'На вынос'}</span></header>
      ${o.misissued ? '<p class="os-error">Повторное приготовление вне очереди</p>' : ''}
      ${o.question ? `<p class="os-error">${esc(o.question)}</p>` : ''}
      ${o.plan_text ? note(o.plan_text) : ''}<div>${items}</div>
      ${o.shelf_hint ? `<strong class="os-success">${esc(o.shelf_hint)}</strong>` : ''}
      ${o.status === 'cooking' && !inHall && !o.shelf_code && !o.shelf_hint ?
        note(o.assembly_at ? 'Ячейку назначим к ' + time(o.assembly_at) : 'Ожидаем свободную ячейку') : ''}
      <div class="os-actions">${actions.join('')}</div>
    </article>`;
  }
  function kitchen(queue) {
    const titles = {start_now: 'Пора начать', cooking: 'Готовится', later: 'Позже', ready: 'Готово'};
    const groups = Object.entries(titles).map(([key, title]) => {
      const orders = queue.columns[key];
      return orders.length ? heading(title + ' / ' + orders.length) +
        `<div class="os-grid">${orders.map(o => kitchenCard(o, queue.server_now)).join('')}</div>` : '';
    }).join('');
    const batch = queue.batch;
    return queue.over_limit.map(x => `<p class="os-error">${esc(foodText(x.text))}</p>`).join('') +
      (batch ? row(`<strong>${esc(foodText(batch.text))}</strong>`, btn('Начать партию', 'batch', batch.pickup_from, 'btn', !batch.startable)) : '') +
      (queue.set_aside.length ? heading('Отложить с витрины') +
        queue.set_aside.map(o => row(esc(foodText(o.text)), btn('Отложил', 'set-aside', o.order_id))).join('') : '') +
      (groups || heading('Очередь кухни') + note('Оплаченные заказы появятся здесь автоматически.'));
  }
  // Меню точки: ассортимент (добавить, изменить, снять с продажи, фото) ведёт администратор кафе,
  // стоп-лист и квоту своей кухни - повар. У Юника позиции общие для залов на этаже 1 и -1.
  const kindLabel = i => i.item_kind === 'cook' ? `готовят ${i.work_min} мин` : 'с витрины';
  function thumb(i) {
    return `<span class="os-thumb" aria-hidden="true">${dishPhoto(i.dish_id, i.photo_url || i.stock_photo_url, i.category, apiBase)}</span>`;
  }
  function menu({ stock, assortment: all }) {
    const today = new Map(stock.items.map(i => [i.dish_id, i]));
    const point = all.point;
    const halls = point.cafes.length > 1
      ? `Позиции общие для залов ${point.cafes.map(c => esc(pickupTitle(c))).join(' и ')}.` : '';
    const groups = Object.entries(all.categories).map(([id, title]) => {
      const items = all.items.filter(i => i.in_menu && i.category === id);
      if (!items.length) return '';
      return heading(title + ' / ' + items.length) + items.map(i => {
        const day = today.get(i.dish_id);
        const status = !day ? '' : !day.available ? '<span class="os-error">В стоп-листе</span>' :
          day.left === null ? '<span class="os-success">В продаже</span>' :
          `<span class="${day.left ? 'os-success' : 'os-error'}">Осталось ${day.left} из ${day.daily_quota}</span>`;
        const details = [kindLabel(i), i.allergens.map(a => allergenNames[a] || a).join(', ').toLowerCase(),
          i.halal && 'халяль'].filter(Boolean).join(' / ');
        return `<div class="os-row os-dish" data-key="d${esc(i.dish_id)}">${thumb(i)}<div class="os-dish-text">
            <div><strong>${esc(i.name)}</strong> <span class="os-price">/ ${rub(i.price_rub)}</span></div>
            ${i.description ? note(i.description) : ''}${note(details)}${status}</div>
          <div class="os-actions">
            ${btn('Изменить', 'dish-edit', i.dish_id)}
            ${day ? btn(day.available ? 'В стоп-лист' : 'В продажу', 'stock', i.dish_id) : ''}
            ${day ? link('Квота', 'quota', i.dish_id) : ''}
            ${day?.available ? link('Закончилось', 'sold-out', i.dish_id) : ''}
          </div></div>`;
      }).join('');
    }).join('');
    const removed = all.items.filter(i => !i.in_menu);
    return `<div class="os-menu-head">
        <div><h2>${esc(point.name)}</h2>${note([halls, 'Стоп-лист и квота - для кухни, выбранной выше.'].filter(Boolean).join(' '))}</div>
        <button type="button" class="btn primary" data-op="dish-add" data-value="">
          <svg class="icon" aria-hidden="true"><use href="/static/icons.svg#plus"></use></svg>Добавить позицию</button>
      </div>
      ${groups || note('В меню пока нет позиций. Нажмите «Добавить позицию».')}
      ${removed.length ? heading('Сняты с продажи / ' + removed.length) + removed.map(i => row(
        `${thumb(i)}<div><strong>${esc(i.name)}</strong> / ${rub(i.price_rub)}${note(categoryNames[i.category] || '')}</div>`,
        btn('Вернуть в меню', 'dish-restore', i.dish_id) + link('Изменить', 'dish-edit', i.dish_id), 'r' + i.dish_id)).join('') : ''}`;
  }

  function dishForm(item, meta) {
    const value = (field, fallback = '') => esc(item?.[field] ?? fallback);
    const kind = item?.item_kind || 'cook';
    const checks = Object.entries(meta.allergens).map(([id, name]) =>
      `<label class="os-check"><input type="checkbox" name="allergens" value="${esc(id)}"
        ${item?.allergens.includes(id) ? 'checked' : ''}>${esc(name)}</label>`).join('');
    return `<div class="os-form-grid">
      <label class="os-wide">Название<input name="name" required minlength="2" maxlength="80" value="${value('name')}"
        placeholder="Например, Суп-пюре из тыквы" autocomplete="off"></label>
      <label class="os-wide">Описание и состав<input name="description" maxlength="200" value="${value('description')}"
        placeholder="Необязательно" autocomplete="off"></label>
      <label>Категория<select name="category" required>${Object.entries(meta.categories).map(([id, name]) =>
        `<option value="${esc(id)}" ${(item?.category || 'hot') === id ? 'selected' : ''}>${esc(name)}</option>`).join('')}</select></label>
      <label>Цена, ₽<input name="price_rub" type="number" inputmode="numeric" min="1" max="5000" required
        value="${value('price_rub')}"></label>
      <fieldset class="os-wide os-kind"><legend>Как готовят</legend>
        ${Object.entries(kinds).map(([id, name]) => `<label class="os-check"><input type="radio" name="item_kind"
          value="${id}" ${kind === id ? 'checked' : ''}>${name}</label>`).join('')}
      </fieldset>
      <label data-cook ${kind === 'cook' ? '' : 'hidden'}>Работа повара, мин<input name="work_min" type="number" min="1" max="${meta.max_work_min}"
        value="${value('work_min', kind === 'cook' ? (item?.work_min || 2) : 2)}"></label>
      <label data-cook ${kind === 'cook' ? '' : 'hidden'}>Готово через, мин<input name="lead_min" type="number" min="1" max="60"
        value="${value('lead_min', kind === 'cook' ? (item?.lead_min || 5) : 5)}"></label>
      <label>Порций на день<input name="daily_quota" type="number" min="0" max="10000" placeholder="Без ограничения"
        value="${value('daily_quota')}"></label>
      <label class="os-check os-halal"><input type="checkbox" name="halal" ${item?.halal ? 'checked' : ''}>Халяль подтверждён</label>
      <fieldset class="os-wide"><legend>Аллергены</legend><div class="os-checks">${checks}</div></fieldset>
      <label class="os-wide os-photo-field">Фото
        <span class="os-photo-pick">${item ? thumb(item) : '<span class="os-thumb" aria-hidden="true"></span>'}
        <input name="photo" type="file" accept="image/jpeg,image/png,image/webp"></span>
        ${item?.photo_url ? '<label class="os-check"><input type="checkbox" name="remove_photo">Убрать фото</label>' : ''}
      </label>
      ${note(`Работа повара - не больше ${meta.max_work_min} мин: блюдо должно помещаться в два окна кухни. ` +
        'Новая цена и время действуют для следующих заказов.')}
    </div>`;
  }

  // Табло - отдельное окно без входа (как в исходной версии). Здесь его предпросмотр и кнопка запуска.
  const boardUrl = id => `${location.origin}/board/${enc(campus.id)}/${enc(id)}`;
  function board(data) {
    const numbers = orders => orders.map(o =>
      `<div data-key="n${o.number}">${o.number}${o.label ? note(o.label) : ''}</div>`).join('') || note('Нет заказов');
    return `<section class="os-board">
       <header><div><h2>${esc(pickupTitle(data))}</h2>
         ${note('Табло открывается в отдельном окне без входа. Перетащите окно на телевизор или второй монитор.')}</div>
         <div class="os-actions">
           <button type="button" class="btn primary" data-op="board-window" data-value="${esc(cafe)}">
             <svg class="icon" aria-hidden="true"><use href="/static/icons.svg#window"></use></svg>Открыть в отдельном окне</button>
           ${navigator.clipboard ? link('Скопировать адрес', 'board-copy', cafe) : ''}
         </div></header>
       <div class="os-split os-board-preview">
        <section>${heading('Готовится / ' + data.preparing.length)}<div class="os-numbers">${numbers(data.preparing)}</div></section>
        <section>${heading('Готово к выдаче / ' + data.ready.length)}<div class="os-numbers os-success">${numbers(data.ready)}</div></section>
       </div>
       ${note('Адрес табло: ' + boardUrl(cafe))}
    </section>`;
  }

  function adminForm() {
    return `<div class="os-split">
      <section>${heading('Заказ за сегодня')}
        <form class="os-inline" data-form="find">${numberInput}<button class="btn primary">Найти</button></form>
        <div data-result></div>
      </section>
      <section>${heading('Задачи кафе')}<div data-list></div></section>
    </div>`;
  }
  function taskList({ tasks: rows }) {
    return rows.map(t => row(
      `<strong>${esc(tasks[t.kind] || 'Задача')} № ${t.number}</strong>
       ${t.amount_rub ? rub(t.amount_rub) : ''}${note(t.reason)}`,
      link('Открыть заказ', 'find', t.number) + btn('Выполнено', 'done', t.id), 't' + t.id
    )).join('') || note('Открытых задач нет.');
  }
  function adminResult(o) {
    const m = o.money;
    return `<article class="os-card">
      <header><h3>№ ${o.number} / ${states[o.status]}</h3><span>${interval(o)}</span></header>
      ${o.shelf_code ? note('Ячейка ' + o.shelf_code) : ''}
      ${o.items.map(i => row(`${esc(i.name)} × ${i.qty}`, i.state === 'active' ? rub(i.price_rub * i.qty) : 'Снято')).join('')}
      <strong>Оплачено ${rub(m.paid_rub)} из ${rub(o.total_rub)}</strong>
      ${m.cancel_reason ? note(m.cancel_reason) : ''}
      ${m.refunds.map(r => note(`Возврат ${rub(r.amount_rub)} / ${refunds[r.status] || r.status}`)).join('')}
      ${m.compensations.map(c => note(`Компенсация ${rub(c.amount_rub)} / ${c.reason}`)).join('')}
      <div class="os-actions">
        ${o.can_cancel ? btn('Отменить заказ', 'cancel', o.order_id, 'btn os-error') : ''}
        ${o.can_refund ? btn('Вернуть деньги', 'refund', o.order_id) : ''}
        ${o.can_unready ? btn('Отменить «Готово»', 'back', o.order_id) : ''}
        ${o.can_mark_misissued ? link('Выдан по ошибке', 'mistake', o.order_id) : ''}
      </div>
    </article>`;
  }

  function load({ cafes, server_now }) {
    return `<div class="os-grid">${cafes.map(c => {
      const shifts = c.windows.map(w => {
        const slot = c.slots.find(s => s.starts_at === w.starts_at);
        const orders = new Map((slot?.orders || []).map(o => [o.order_id, o.number]));
        c.segments.filter(s => s.starts_at < w.ends_at && s.ends_at > w.starts_at)
          .forEach(s => orders.set(s.order_id, s.number));
        const active = w.starts_at <= server_now && w.ends_at > server_now;
        return `<tr class="${active ? 'os-now' : ''}">
          <th scope="row">${time(w.starts_at)}</th>
          <td class="${w.closed ? 'os-error' : ''}">${w.lanes.map(l =>
            `<span class="${l.over ? 'os-error' : ''}" title="Повар ${l.lane}">${l.used_min}/${l.cap_min}</span>`).join(' ')}</td>
          <td class="${slot?.closed ? 'os-error' : ''}">${slot ? slot.counter_used + '/' + slot.counter_cap : '-'}</td>
          <td>${slot ? slot.shelf_used + '/' + c.shelf_cells : '-'}</td>
          <td>${[...orders].map(([id, n]) => link(n, 'plan', id)).join(' ') || '-'}</td>
        </tr>`;
      }).join('');
      return `<section data-key="c${esc(c.cafe_id)}">${heading(pickupTitle(c))}
        ${row(c.accepting ? 'Принимает заказы' : 'Приём закрыт',
          link('Доля предзаказа ' + Math.round(c.preorder_share * 100) + '%', 'share', c.cafe_id))}
        ${c.windows.flatMap(w => w.over_limit.map(text => `<p class="os-error">${time(w.starts_at)} / ${esc(text)}</p>`)).join('')}
        ${shifts ? `<table class="os-table"><thead><tr><th>Время</th><th>Повара, мин</th><th>Выдача</th><th>Ячейки</th><th>Заказ</th></tr></thead>
          <tbody>${shifts}</tbody></table>${note('Нажмите номер заказа, чтобы увидеть план приготовления.')}`
          : note('В ближайший час выдач нет.')}
      </section>`;
    }).join('')}</div>`;
  }

  function demoForm() {
    return `<div class="os-split">
      <section>${heading('Время предзаказов')}
        <form class="os-inline" data-form="clock">
          <label>Время по Москве<input name="time" type="time" value="11:55" required></label>
          <label>Скорость<select name="speed">${[1, 2, 5, 10].map(v => `<option value="${v}">×${v}</option>`).join('')}</select></label>
          <button class="btn">Применить</button>
        </form>
        <div class="os-actions">${btn('11:55 ×2', 'clock', '11:55')}${btn('12:21', 'clock', '12:21')}${btn('12:25', 'clock', '12:25')}
          ${link('Текущее время', 'clock', 'normal')}</div>
        ${heading('Сброс демонстрации')}
        ${btn('Сбросить демо', 'reset', '', 'btn os-error')}
      </section>
      <section>${heading('Наплыв перед переменой')}
        ${note('20 тестовых студентов оформят заказы за одну минуту по часам сервиса.')}
        <div data-list></div>
      </section>
    </div>`;
  }
  function rush(data) {
    const run = data.run;
    if (!run) return `<div class="os-actions">${btn('Запустить наплыв', 'rush', '', 'btn primary')}</div>`;
    const outcome = { on_time: 'Вовремя', later: 'Позже', none: 'Нет мест' };
    return `<p><strong>${run.done} из ${run.total} / к ${time(run.wanted_at)}</strong></p>
      ${data.text ? note(data.text) : ''}${run.note ? note(run.note) : ''}
      ${(data.attempts || []).map(a => row(
        `${a.attempt}. ${esc(outcome[a.outcome])} ${a.offered ? '/ ' + time(a.offered) : ''}`,
        a.number ? '№ ' + a.number + ' / этаж ' + a.floor : '-')).join('')}`;
  }
  const views = {
    kitchen: { path: '/kitchen/queue', view: kitchen },
    pickup: { path: '/pickup/queue', view: pickupQueue, form: pickupForm },
    menu: {
      view: menu, every: 15000,
      load: async as => {
        const [stock, all] = await Promise.all([api('/kitchen/menu', { account: as }),
          api('/admin/menu', { account: 'admin-' + cafe })]);
        return { stock, assortment: all, server_now: stock.server_now, clock_speed: stock.clock_speed };
      },
    },
    board: { view: board },
    admin: { path: '/admin/tasks', view: taskList, form: adminForm },
    load: { path: '/admin/load', view: load },
    demo: { path: '/demo/rush', view: rush, form: demoForm },
  };
  let lastMarkup = '', lastRefresh = 0;
  // Звук на новые оплаченные заказы (кухня) и на готовые (выдача) после «Начать смену».
  function signalNew(res) {
    if (section !== 'kitchen' && section !== 'pickup') return;
    const ids = section === 'kitchen'
      ? Object.entries(res.columns).filter(([key]) => key !== 'ready').flatMap(([, list]) => list.map(o => o.order_id))
      : res.orders.filter(o => o.status === 'ready').map(o => o.order_id);
    if (seen && shiftStarted() && ids.some(id => !seen.has(id))) beep(section === 'kitchen' ? 'new' : 'ready');
    seen = new Set(ids);
  }
  async function refresh() {
    if (!cafe || loading || dialog.open || signal.aborted) return;
    loading = true;
    lastRefresh = Date.now();
    const run = ++version;
    const { path, view, load } = views[section];
    try {
      const res = await (load ? load(account) : api(path || '/board/' + enc(cafe), { account }));
      if (run !== version || signal.aborted) return;
      if (res.server_now) updateClock(res);
      signalNew(res);
      data = res;
      const markup = view(res);
      shown.set(section + ':' + cafe, { markup, data: res });
      if (markup !== lastMarkup) {
        const list = el('[data-list]');
        const focus = list.contains(document.activeElement) ? document.activeElement.dataset : null;
        // Обновляем на месте: фото, фокус и прокрутка остаются, экран не мигает.
        morph(list, markup);
        if (focus) [...list.querySelectorAll('button')].find(
          b => b.dataset.op === focus.op && b.dataset.value === focus.value && b !== document.activeElement
        )?.focus({ preventScroll: true });
        lastMarkup = markup;
      }
    } catch (error) {
      if (run === version && !signal.aborted) {
        if (!lastMarkup) el('[data-list]').textContent = 'Не удалось получить данные.';
        notify(error.message, true);
      }
    } finally {
      if (run === version) {
        loading = false;
        content.style.minHeight = '';
        const list = el('[data-list]');
        if (list) {
          list.inert = false;
          list.removeAttribute('aria-busy');
        }
        if (!ready) {
          ready = true;
          onReady?.();
        }
      }
    }
  }

  // Пока сотрудник на одной вкладке, остальные загружаются заранее: переключение без «Загрузка…».
  async function prefetch() {
    const forCafe = cafe;
    for (const next of Object.keys(sections)) {
      if (signal.aborted || cafe !== forCafe) return;
      if ((next === 'demo' && !testTools) || shown.has(next + ':' + forCafe)) continue;
      const who = roles[next] ? roles[next] + '-' + forCafe : person;
      const { path, view, load } = views[next];
      try {
        const res = await (load ? load(who) : api(path || '/board/' + enc(forCafe), { account: who }));
        if (!signal.aborted && cafe === forCafe && !shown.has(next + ':' + forCafe))
          shown.set(next + ':' + forCafe, { markup: view(res), data: res });
      } catch { /* Раздел загрузится, когда его откроют. */ }
    }
  }

  function openSection(next) {
    const height = content.offsetHeight;
    // Другое кафе на той же вкладке: прежний список стоит на месте и чуть бледнеет, пока не придёт новый.
    const previous = next === section ? el('[data-list]')?.innerHTML : '';
    version++;
    section = next;
    loading = false;
    lastMarkup = '';
    ticket = found = data = pending = null;
    account = roles[next] ? roles[next] + '-' + cafe : person;
    seen = null;
    notify('');
    // Выбор кафе не нужен «Нагрузке» и «Демо», но место за ним остаётся: вкладки и список не сдвигаются.
    const cafeOff = next === 'load' || next === 'demo';
    el('.os-cafe').classList.toggle('os-cafe-off', cafeOff);
    el('.os-cafe').inert = cafeOff;
    for (const b of page.querySelectorAll('.os-tab')) b.setAttribute('aria-pressed', b.dataset.value === next);
    content.innerHTML = views[next].form?.() || '<div data-list></div>';
    for (const field of content.querySelectorAll('select')) orderSelect(field);
    // Раздел, который уже открывали или загрузили заранее, виден сразу; свежие данные придут следом.
    const saved = shown.get(next + ':' + cafe);
    if (saved) {
      el('[data-list]').innerHTML = saved.markup;
      lastMarkup = saved.markup;
      data = saved.data;
    } else if (previous) {
      const list = el('[data-list]');
      list.innerHTML = previous;
      list.inert = true;
      list.setAttribute('aria-busy', 'true');
    } else {
      // Пока грузится новый раздел, высота держится: страница не схлопывается и не прыгает.
      if (height) content.style.minHeight = height + 'px';
      el('[data-list]').textContent = 'Загрузка…';
    }
    if (next === 'pickup' && matchMedia('(pointer: fine)').matches) el('[name="code"]').focus({ preventScroll: true });
    connectLive();
    refresh();
    clearTimeout(prefetchTimer);
    prefetchTimer = setTimeout(prefetch, 1200);
  }

  // Живое обновление: событие кафе - и экран перечитывает данные, не дожидаясь таймера.
  function connectLive() {
    stream?.abort();
    clearTimeout(liveTimer);
    const path = streams[section];
    if (!path || !cafe || signal.aborted) return setLive(false, true);
    setLive(false);
    stream = new AbortController();
    const who = section === 'load' ? person : (section === 'pickup' ? 'cashier-' : 'cook-') + cafe;
    liveStream(apiBase + path, {
      headers: { 'X-Food-Account': who, ...(token ? { Authorization: 'Bearer ' + token } : {}) },
      signal: stream.signal,
      onState: setLive,
      onEvent: () => {
        clearTimeout(liveTimer);
        liveTimer = setTimeout(() => { if (!busy) refresh(); }, 250);
      },
    });
  }
  // «В эфире» не мигает: переподключение и смена вкладки до 3 секунд надпись не гасят, место под неё всегда занято.
  function setLive(on, now = false) {
    live = on;
    clearTimeout(liveOff);
    const label = el('.os-live');
    if (on) label.classList.add('on');
    else if (now) label.classList.remove('on');
    else liveOff = setTimeout(() => label.classList.remove('on'), 3000);
  }

  async function init() {
    const res = await api('/cafes', { account: person });
    if (signal.aborted) return;
    if (!res.cafes.length) throw new Error('В этом корпусе нет доступных кафе.');
    updateClock(res);
    cafes = res.cafes;
    select.innerHTML = res.cafes.map(c =>
      `<option value="${esc(c.id)}">${esc(pickupTitle(c))}</option>`).join('');
    select.disabled = res.cafes.length < 2;
    cafe = select.value;
    openSection('kitchen');
  }

  function ask(title, body, accept = 'Подтвердить', danger = false) {
    promptForm.innerHTML = `<h2 id="os-title">${esc(title)}</h2>${body}
      <div class="os-actions">
        ${accept ? `<button type="submit" class="btn ${danger ? 'os-error' : 'primary'}">${esc(accept)}</button>` : ''}
        ${btn(accept ? 'Отмена' : 'Закрыть', 'dismiss')}
      </div>`;
    for (const field of promptForm.querySelectorAll('select')) orderSelect(field);
    dialog.returnValue = '';
    dialog.showModal();
    return new Promise(resolve => {
      dialog.onclose = () => {
        if (dialog.returnValue !== 'ok') return resolve(null);
        const form = new FormData(promptForm);
        resolve(Object.assign(Object.fromEntries(form), { form }));
      };
    });
  }

  function post(path, body, method = 'POST', as = account) {
    // Ключ сохраняется при повторе запроса, если соединение разорвалось до ответа.
    const action = JSON.stringify([as, path, body]);
    if (pending?.action !== action) pending = { action, key: crypto.randomUUID() };
    return api(path, { account: as, body, method, idempotent: method === 'POST' ? pending.key : false })
      .then(result => { pending = null; return result; }, error => {
        if (error.status && error.status < 500) pending = null;
        throw error;
      });
  }
  // Прежняя карточка остаётся до ответа и сменяется новой на месте; при ошибке убираем её.
  async function find(number) {
    const result = el('[data-result]');
    found = null;
    result.inert = true;
    result.setAttribute('aria-busy', 'true');
    try {
      const order = await api('/admin/orders?number=' + enc(number), { account });
      if (signal.aborted) return;
      found = order;
      morph(result, adminResult(order));
    } catch (error) {
      result.replaceChildren();
      throw error;
    } finally {
      result.inert = false;
      result.removeAttribute('aria-busy');
    }
  }
  async function scan(body) {
    ticket = null;
    const result = el('[data-result]');
    result.inert = true;
    result.setAttribute('aria-busy', 'true');
    try {
      const card = await api('/pickup/scan', { account, method: 'POST', body });
      if (signal.aborted) return;
      ticket = { card, body };
      morph(result, scanResult(card));
      page.querySelectorAll('form[data-form]').forEach(f => f.reset());
    } catch (error) {
      result.replaceChildren();
      throw error;
    } finally {
      result.inert = false;
      result.removeAttribute('aria-busy');
    }
  }

  // Камера работает только пока открыт диалог кассира. В API уходит только текст QR.
  async function readQr() {
    const devices = await listCameras();
    const closed = ask('Покажите QR-код заказа', `<div class="os-scan">
        <video muted playsinline aria-label="Изображение с камеры"></video><span class="os-scan-frame" aria-hidden="true"></span>
      </div>
      ${devices.length > 1 ? `<label>Камера<select name="camera">${devices.map(d =>
        `<option value="${esc(d.id)}">${esc(d.label)}</option>`).join('')}</select></label>` : ''}
      <p class="hint" data-scan-status role="status">Включаем камеру…</p>`, null);
    const video = el('dialog video');
    const status = el('[data-scan-status]');
    let current = null;
    const start = deviceId => {
      current?.stop();
      current = scanQr(video, { deviceId });
      current.result.then(() => {}, () => {});
      video.onplaying = () => { status.textContent = 'Поднесите QR-код к камере. Номер и код можно ввести вручную.'; };
      return current.result;
    };
    const picker = el('dialog [name="camera"]');
    const found = new Promise((resolve, reject) => {
      const run = deviceId => start(deviceId).then(code => code && resolve(code), reject);
      if (picker) picker.onchange = () => run(picker.value);
      run(undefined);
    });
    const hidden = () => { if (document.hidden && dialog.open) dialog.close(); };
    document.addEventListener('visibilitychange', hidden);
    scanner = () => current?.stop();
    try {
      const code = await Promise.race([closed.then(() => null), found]);
      if (code) beep('new');
      return code;
    } catch (error) {
      throw new Error(cameraError(error));
    } finally {
      current?.stop();
      scanner = null;
      document.removeEventListener('visibilitychange', hidden);
      if (dialog.open) dialog.close();
    }
  }

  // Фото уменьшаем в браузере: на сервер уходит JPEG до 1280 пикселей, а не снимок с телефона на 8 МБ.
  async function shrinkPhoto(file) {
    if (!file?.size) return null;
    if (!/^image\/(jpeg|png|webp)$/.test(file.type)) throw new Error('Подойдёт фото в формате JPEG, PNG или WebP.');
    const bitmap = await createImageBitmap(file).catch(() => { throw new Error('Не удалось открыть фото.'); });
    const scale = Math.min(1, 1280 / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    return new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.86));
  }

  function dishBody(fields, form) {
    const number = name => fields[name] === '' || fields[name] === undefined ? null : Number(fields[name]);
    const body = {
      name: fields.name.trim(), description: fields.description.trim() || null, category: fields.category,
      price_rub: number('price_rub'), item_kind: fields.item_kind, allergens: form.getAll('allergens'),
      halal: form.has('halal'),
    };
    if (body.item_kind === 'cook') Object.assign(body, { work_min: number('work_min'), lead_min: number('lead_min') });
    const quota = number('daily_quota');
    return { body, quota };
  }

  // Если сервер отклонил данные (например, такое название уже есть), форма открывается снова
  // с введёнными значениями и причиной - ничего не нужно набирать заново.
  async function editDish(item) {
    const meta = data.assortment;
    const admin = 'admin-' + cafe;
    let draft = item, problem = '';
    for (;;) {
      const result = await ask(item ? 'Изменить позицию' : 'Новая позиция / ' + meta.point.name,
        (problem ? `<p class="os-error" role="alert">${esc(problem)}</p>` : '') + dishForm(draft, meta),
        item ? 'Сохранить' : 'Добавить в меню');
      if (!result) return;
      const { body, quota } = dishBody(result, result.form);
      let saved, photo;
      try {
        photo = await shrinkPhoto(result.form.get('photo'));
        if (item) {
          const changes = {};
          for (const [key, value] of Object.entries(body)) {
            if (JSON.stringify(value) !== JSON.stringify(item[key] ?? null)) changes[key] = value;
          }
          if (quota !== item.daily_quota) Object.assign(changes, quota === null ? { clear_quota: true } : { daily_quota: quota });
          saved = Object.keys(changes).length ? await post('/admin/menu/' + enc(item.dish_id), changes, 'PATCH', admin) : item;
        } else {
          saved = await post('/admin/menu', quota === null ? body : { ...body, daily_quota: quota }, 'POST', admin);
        }
      } catch (error) {
        if (error.status >= 500 || (error.status === undefined && !/фото/i.test(error.message))) throw error;
        problem = error.message;
        draft = { ...item, ...body, daily_quota: quota, photo_url: item?.photo_url, dish_id: item?.dish_id };
        continue;
      }
      try {
        if (photo) await api('/admin/menu/' + enc(saved.dish_id) + '/photo', { account: admin, method: 'PUT', body: photo });
        else if (item?.photo_url && result.remove_photo) {
          await api('/admin/menu/' + enc(saved.dish_id) + '/photo', { account: admin, method: 'DELETE' });
        }
      } catch (error) {
        throw new Error(`«${saved.name}» сохранено, но фото не загружено: ${error.message}`);
      }
      return item ? `«${saved.name}» сохранено` : `«${saved.name}» добавлено в меню ${meta.point.name}`;
    }
  }

  function shiftTime(value, speed) {
    if (!clockDay) throw new Error('Подождите, пока загрузятся часы сервиса.');
    const body = value === 'normal' ? { normal: true } : { set: clockDay + 'T' + value + ':00+03:00', speed };
    return post('/demo/clock', body);
  }

  async function act(op, value, fields) {
    const kitchenOrder = '/kitchen/orders/' + enc(value);
    const menuItem = '/kitchen/menu/' + enc(value);
    switch (op) {
      case 'refresh':
        if (!cafe) return init();
        if (found) await find(found.number);
        return;
      case 'batch': {
        const res = await post('/kitchen/batches/start', { pickup_from: value });
        return 'Заказов в партии - ' + res.started.length;
      }
      case 'set-aside': case 'start': case 'ready': case 'delay': case 'unready': {
        const res = await post(kitchenOrder + '/' + op);
        return '№ ' + res.number + ' / ' + (op === 'set-aside' ? 'Позиции отложены' : states[res.status]);
      }
      case 'shortage': {
        const [id, item] = value.split('/');
        const order = Object.values(data.columns).flat().find(o => o.order_id === Number(id));
        const dish = order.items.find(i => i.item_id === Number(item));
        const result = await ask('Не хватает блюда / № ' + order.number,
          `<label>${esc(dish.name)} / сколько порций не хватает
          <input name="qty" type="number" min="1" max="${dish.qty}" required value="1"></label>
          ${note('Если в заказе не останется позиций, он отменится с возвратом денег.')}`, 'Сообщить');
        if (!result) return;
        const res = await post(`/kitchen/orders/${id}/items/${item}/unavailable`, { missing_qty: Number(result.qty) });
        return res.cancelled ? 'Заказ отменён' : 'Студенту отправлен вопрос о составе заказа';
      }
      case 'shelf': {
        const result = await ask('Сменить ячейку',
          '<label>Новая ячейка<input name="shelf" required minlength="3" maxlength="8" placeholder="Б-4"></label>', 'Сменить');
        if (!result) return;
        await post(kitchenOrder + '/shelf', { shelf_code: result.shelf.trim() });
        return 'Ячейка изменена';
      }
      case 'shift': {
        const result = await startShift();
        const button = page.querySelector('[data-op="shift"]');
        button?.replaceWith(Object.assign(document.createElement('span'), { className: 'os-shift',
          textContent: 'Смена идёт' + (result.sound ? '' : ' / без звука') + (result.awake ? '' : ' / экран может погаснуть') }));
        return 'Смена начата: новые заказы со звуком, экран не гаснет';
      }
      case 'board-window': {
        const opened = window.open(boardUrl(value), 'pulse-board-' + value, 'popup=yes,width=1280,height=800');
        if (!opened) throw new Error('Браузер заблокировал окно. Разрешите всплывающие окна для этого сайта.');
        opened.focus();
        return 'Табло открыто в отдельном окне';
      }
      case 'board-copy':
        await navigator.clipboard.writeText(boardUrl(value));
        return 'Адрес табло скопирован';
      case 'dish-add':
        return editDish(null);
      case 'dish-edit':
        return editDish(data.assortment.items.find(i => i.dish_id === value));
      case 'dish-restore': {
        const item = await post('/admin/menu/' + enc(value), { in_menu: true }, 'PATCH', 'admin-' + cafe);
        return `«${item.name}» снова в меню`;
      }
      case 'stock': case 'quota': case 'sold-out': {
        const item = data.stock.items.find(i => i.dish_id === value);
        if (!item) throw new Error('Позиции нет в меню этой кухни.');
        if (op === 'sold-out') {
          if (!await ask('Закончилось блюдо «' + item.name + '»?',
            note('Блюдо исчезнет из продажи. В уже оплаченных заказах до начала готовки возможны отмены с возвратом.'), 'Подтвердить', true)) return;
          const result = await post(menuItem + '/unavailable');
          return `Уведомлено студентов - ${result.asked.length}. Отменено заказов - ${result.cancelled.length}.`;
        }
        let body = { available: !item.available };
        if (op === 'quota') {
          const result = await ask(item.name,
            `<label>Порций на день<input name="quota" type="number" min="0" placeholder="Без ограничения" value="${item.daily_quota ?? ''}"></label>
            ${note('Оставьте поле пустым, чтобы снять ограничение.')}`, 'Сохранить');
          if (!result) return;
          body = result.quota ? { daily_quota: Number(result.quota) } : { clear_quota: true };
        }
        await post(menuItem, body, 'PATCH');
        return 'Меню обновлено';
      }
      case 'manual': return scan({number: Number(fields.number), short_code: fields.short_code});
      case 'qr': return scan({code: fields.code.trim()});
      case 'camera': {
        const code = await readQr();
        if (code && !signal.aborted) await scan({ code });
        return;
      }
      case 'issue': {
        if (!ticket || ticket.card.order_id !== Number(value)) return;
        const number = ticket.card.number;
        await post('/pickup/' + enc(value) + '/issue', ticket.body);
        if (signal.aborted) return;
        ticket = null;
        el('[data-result]').replaceChildren();
        el('[name="code"]').focus();
        return 'Заказ № ' + number + ' выдан';
      }
      case 'discard':
        ticket = null;
        el('[data-result]').replaceChildren();
        return;
      case 'clear':
        await post('/pickup/shelves/' + enc(value) + '/clear');
        return 'Ячейка ' + value + ' свободна';
      case 'find':
        return find(fields?.number || value);
      case 'done':
        await post('/admin/tasks/' + enc(value) + '/done');
        return 'Задача закрыта';
      case 'cancel': case 'refund': case 'back': case 'mistake': {
        if (!found || found.order_id !== Number(value)) return;
        const labels = { cancel: 'Отменить заказ', refund: 'Вернуть деньги за заказ',
          back: 'Отменить «Готово» для заказа', mistake: 'Подтвердить ошибочную выдачу заказа' };
        const items = found.items.filter(i => i.state === 'active');
        let form = '';
        if (op === 'refund') form = `<label>Состав возврата<select name="item">
          <option value="">Заказ целиком</option>${items.map(i =>
            `<option value="${i.item_id}">${esc(i.name)} × ${i.qty}</option>`).join('')}</select></label>
          <label hidden>Порций<input type="number" name="qty" min="1" placeholder="Все"></label>`;
        if (op === 'cancel' || op === 'refund') form += '<label>Причина<input name="reason" minlength="3" maxlength="200" required></label>';
        if (op === 'mistake') form = note('Кухня начнёт готовить заказ заново.');
        const result = await ask(labels[op] + ' № ' + found.number + '?', form, 'Подтвердить', true);
        if (!result) return;
        const body = result.reason ? { reason: result.reason.trim() } : undefined;
        if (result.item) Object.assign(body, {item_id: Number(result.item), qty: Number(result.qty) || null});
        const endpoint = {back: 'unready', mistake: 'misissued'}[op] || op;
        await post('/admin/orders/' + enc(value) + '/' + endpoint, body);
        if (!signal.aborted) await find(found.number);
        return 'Заказ обновлён';
      }
      case 'share': {
        const current = data.cafes.find(c => c.cafe_id === value);
        const result = await ask(pickupTitle(current), `<label>Доля предзаказа, %<input type="number" name="share" min="1" max="100"
          value="${Math.round(current.preorder_share * 100)}" required></label>${note('Изменятся только будущие интервалы.')}`, 'Сохранить');
        if (!result) return;
        await post('/admin/cafes/' + enc(value), { preorder_share: Number(result.share) / 100 }, 'PATCH');
        return 'Доля изменена';
      }
      case 'plan': {
        const res = await api('/admin/orders/' + enc(value) + '/plan', { account });
        if (signal.aborted) return;
        await ask('Заказ № ' + res.number, `<strong>Выдача ${interval(res)}</strong>` +
          res.segments.map(s => row(esc(s.dish) + ' / повар ' + s.lane, time(s.starts_at) + '-' + time(s.ends_at))).join(''), null);
        return;
      }
      case 'clock':
        await shiftTime(fields?.time || value, fields ? Number(fields.speed) : value === '11:55' ? 2 : 1);
        return 'Время сервиса изменено';
      case 'rush':
        await post('/demo/rush');
        return 'Наплыв запущен';
      case 'reset':
        if (data?.run?.state === 'running') throw new Error('Дождитесь окончания наплыва.');
        if (!await ask('Сбросить демо в корпусе ' + campus.code + '?',
          note('Будут удалены тестовые заказы, платежи, замеры предзаказа и результаты наплыва. Настройки часов сбросятся.'),
          'Удалить данные демо', true)) return;
        await post('/demo/reset');
        return 'Демо сброшено';
    }
  }

  async function run(op, value, fields) {
    if (busy || signal.aborted) return;
    if (!cafe && op !== 'refresh') return;
    if (op === 'section') return openSection(value);
    busy = true;
    version++;
    loading = false;
    if (message.classList.contains('os-error')) notify('');
    page.setAttribute('aria-busy', 'true');
    try {
      const result = await act(op, value, fields);
      if (result && !signal.aborted) notify(result);
    } catch (error) {
      if (!signal.aborted) notify(error.message, true);
    } finally {
      busy = false;
      page.removeAttribute('aria-busy');
      refresh();
    }
  }

  select.onchange = () => {
    if (busy) { select.value = cafe; return; }
    cafe = select.value;
    openSection(section);
  };
  promptForm.onchange = event => {
    if (event.target.name === 'item_kind') {
      for (const label of promptForm.querySelectorAll('[data-cook]')) {
        label.hidden = event.target.value !== 'cook';
        label.querySelector('input').required = event.target.value === 'cook';
      }
      return;
    }
    if (event.target.name === 'photo') {
      // Предпросмотр выбранного фото до отправки; в карточке оно будет обрезано так же.
      const file = event.target.files[0];
      const slot = promptForm.querySelector('.os-photo-pick .os-thumb');
      if (preview) URL.revokeObjectURL(preview);
      preview = file && /^image\//.test(file.type) ? URL.createObjectURL(file) : null;
      if (slot && preview) slot.innerHTML = `<span class="fm-photo fm-photo-own"><img src="${preview}" alt=""></span>`;
      return;
    }
    if (event.target.name !== 'item') return;
    const qty = promptForm.elements.qty;
    const item = found.items.find(i => i.item_id === Number(event.target.value));
    qty.closest('label').hidden = !item;
    qty.value = '';
    if (item) qty.max = item.qty;
  };
  page.onclick = event => {
    const button = event.target.closest('button[data-op]');
    if (!button) return;
    if (button.dataset.op === 'dismiss') dialog.close();
    else run(button.dataset.op, button.dataset.value);
  };
  page.onsubmit = event => {
    event.preventDefault();
    const form = event.target;
    if (form === promptForm) dialog.close('ok');
    else run(form.dataset.form, null, Object.fromEntries(new FormData(form)));
  };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && dialog.open && el('dialog video')) dialog.close();
  }, { signal });
  run('refresh');
  // Без потока событий экран обновляется каждые 4 секунды, с потоком - раз в 20 секунд для сверки.
  const timer = setInterval(() => {
    const every = views[section]?.every || (live ? 20000 : 4000);
    if (busy || document.hidden || root.closest('[inert]') || Date.now() - lastRefresh < every - 500) return;
    refresh();
  }, 1000);
  return () => {
    scope.abort();
    stream?.abort();
    scanner?.();
    clearTimeout(liveTimer);
    clearTimeout(liveOff);
    clearTimeout(prefetchTimer);
    clearInterval(timer);
    clearTimeout(messageTimeout);
    if (dialog.open) dialog.close();
    ticket = pending = null;
    page.remove();
  };
}
