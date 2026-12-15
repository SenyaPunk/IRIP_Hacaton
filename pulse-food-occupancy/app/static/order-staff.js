// Экран оператора. Права на каждое действие, сроки и переходы проверяет API.
const sections = {
  kitchen: 'Кухня', pickup: 'Выдача', board: 'Табло', menu: 'Стоп-лист',
  admin: 'Заказы', load: 'Нагрузка', demo: 'Демо',
};
const roles = { kitchen: 'cook', menu: 'cook', pickup: 'cashier', admin: 'admin' };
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
const interval = o => time(o.pickup_from) + '–' + time(o.pickup_to);
const rub = n => Number(n).toLocaleString('ru-RU') + ' ₽';
const enc = encodeURIComponent;

export function renderStaffOrders(root, { api, campus, escapeText, testTools }) {
  const esc = s => escapeText(s ?? '').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const btn = (label, action, value = '', cls = 'btn', disabled = false) =>
    `<button type="button" class="${cls}" data-op="${action}" data-value="${esc(value)}" ${disabled ? 'disabled' : ''}>${esc(label)}</button>`;
  const link = (label, action, value) => btn(label, action, value, 'link');
  const heading = label => `<h2 class="divider">${esc(label)}</h2>`;
  const note = text => `<p class="hint">${esc(text)}</p>`;
  const row = (content, actions) => `<div class="os-row"><div>${content}</div><div class="os-actions">${actions}</div></div>`;
  const numberInput = '<input name="number" inputmode="numeric" pattern="[1-9][0-9]*" maxlength="9" placeholder="№ заказа" aria-label="Номер заказа" required>';
  const person = 'service-admin';
  const page = document.createElement('div');
  page.className = 'os-staff';
  page.innerHTML = `
    <div class="os-controls">
      <select aria-label="Кафе" data-cafe disabled><option>Загружаем кафе…</option></select>
      <time class="os-time" aria-label="Время сервиса"></time>
      ${btn('Обновить', 'refresh', '', 'link')}
    </div>
    <div class="os-tabs" role="group" aria-label="Рабочее место">
      ${Object.entries(sections).filter(([id]) => id !== 'demo' || testTools).map(([v, title]) => btn(title, 'section', v, 'os-tab')).join('')}
    </div>
    <p class="os-message" role="status" hidden></p>
    <div class="os-content"></div>
    <dialog aria-labelledby="os-title"><form></form></dialog>`;
  root.replaceChildren(page);
  const el = selector => page.querySelector(selector);
  const select = el('[data-cafe]'), content = el('.os-content'), message = el('.os-message');
  const dialog = el('dialog'), promptForm = el('dialog form');
  const scope = new AbortController();
  const { signal } = scope;
  let section = 'kitchen', cafe, data, account, ticket, found, clockDay;
  let version = 0, loading = false, busy = false, messageTimeout;
  let pending;
  function notify(text, error = false) {
    clearTimeout(messageTimeout);
    message.textContent = text;
    message.hidden = !text;
    message.classList.toggle('os-error', error);
    if (!error) messageTimeout = setTimeout(() => { message.hidden = true; }, 5000);
  }
  function updateClock(res) {
    if (!res.server_now) return;
    clockDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Moscow' }).format(new Date(res.server_now));
    el('.os-time').textContent = time(res.server_now) + ' МСК' + (res.clock_speed > 1 ? ' ×' + res.clock_speed : '');
  }

  // Кассир видит только результат последней успешной проверки кода. Поля ввода
  // и найденный заказ не пересоздаются при обновлении очереди.
  function pickupForm() {
    const camera = globalThis.BarcodeDetector && navigator.mediaDevices?.getUserMedia;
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
        ${camera ? link('Сканировать камерой', 'camera') : ''}
        <div data-result></div>
      </section>
      <section>${heading('Заказы стойки')}<div data-list></div></section>
    </div>`;
  }
  function scanResult(card) {
    return `<article class="os-card">
      <h3>${esc(card.headline)}</h3>
      <strong class="os-success">${esc(card.where)}</strong>
      ${card.misissued ? '<p class="os-error">Ранее выдан по ошибке. Проверьте пакет.</p>' : ''}
      ${note((card.early ? 'Выдача раньше срока' : 'Выдача') + ' ' + interval(card))}
      ${card.items.map(i => `<div>${esc(i.name)} × ${i.qty}${i.note ? note(i.note) : ''}</div>`).join('')}
      <div class="os-actions">${btn('Выдать № ' + card.number, 'issue', card.order_id, 'btn primary')}${btn('Отмена', 'discard')}</div>
    </article>`;
  }
  function pickupQueue(queue) {
    return queue.tasks.map(t => row(esc(t.text), btn('Убрал', 'clear', t.shelf_code))).join('') +
      (queue.orders.map(o => row(
        `<strong>№ ${o.number}</strong> · ${interval(o)}${note(o.shelf_code ? 'Ячейка ' + o.shelf_code : o.dine === 'dine_in' ? 'В зале' : 'С собой')}
         ${o.misissued ? '<p class="os-error">Ошибка выдачи</p>' : ''}`,
        `<span class="${o.status === 'ready' ? 'os-success' : ''}">${states[o.status]}</span>`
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
    return `<article class="os-card">
      <header><h3>№ ${o.number}</h3><span>${interval(o)}</span><span class="hint">${inHall ? 'В зале' : 'С собой'}</span></header>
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
      return orders.length ? heading(title + ' · ' + orders.length) +
        `<div class="os-grid">${orders.map(o => kitchenCard(o, queue.server_now)).join('')}</div>` : '';
    }).join('');
    const batch = queue.batch;
    return queue.over_limit.map(x => `<p class="os-error">${esc(x.text)}</p>`).join('') +
      (batch ? row(`<strong>${esc(batch.text)}</strong>`, btn('Начать партию', 'batch', batch.pickup_from, 'btn', !batch.startable)) : '') +
      (queue.set_aside.length ? heading('Отложить с витрины') +
        queue.set_aside.map(o => row(esc(o.text), btn('Отложил', 'set-aside', o.order_id))).join('') : '') +
      (groups || heading('Очередь кухни') + note('Оплаченные заказы появятся здесь автоматически.'));
  }
  function menu({ items }) {
    return heading('Блюда на сегодня') + items.map(i => row(
      `<strong>${esc(i.name)}</strong> · ${rub(i.price_rub)}
       ${note(!i.available ? 'В стоп-листе' : i.left === null ? 'В продаже' : `Осталось ${i.left} из ${i.daily_quota}`)}`,
      link('Квота', 'quota', i.dish_id) +
      btn(i.available ? 'В стоп-лист' : 'В продажу', 'stock', i.dish_id) +
      link('Закончилось', 'sold-out', i.dish_id)
    )).join('');
  }
  function board(data) {
    const numbers = orders => orders.map(o =>
      `<div>${o.number}${o.label ? note(o.label) : ''}</div>`).join('') || note('Нет заказов');
    return `<section class="os-board">
       <header><h2>Стойка ${esc(data.counter)} · ${esc(campus.code)}</h2>
       ${document.fullscreenEnabled ? link('Во весь экран', 'fullscreen') : ''}</header>
       <div class="os-split">
        <section>${heading('Готовится')}<div class="os-numbers">${numbers(data.preparing)}</div></section>
        <section>${heading('Можно забирать')}<div class="os-numbers os-success">${numbers(data.ready)}</div></section>
       </div>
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
      link('Открыть заказ', 'find', t.number) + btn('Выполнено', 'done', t.id)
    )).join('') || note('Открытых задач нет.');
  }
  function adminResult(o) {
    const m = o.money;
    return `<article class="os-card">
      <header><h3>№ ${o.number} · ${states[o.status]}</h3><span>${interval(o)}</span></header>
      ${o.shelf_code ? note('Ячейка ' + o.shelf_code) : ''}
      ${o.items.map(i => row(`${esc(i.name)} × ${i.qty}`, i.state === 'active' ? rub(i.price_rub * i.qty) : 'Снято')).join('')}
      <strong>Оплачено ${rub(m.paid_rub)} из ${rub(o.total_rub)}</strong>
      ${m.cancel_reason ? note(m.cancel_reason) : ''}
      ${m.refunds.map(r => note(`Возврат ${rub(r.amount_rub)} · ${refunds[r.status] || r.status}`)).join('')}
      ${m.compensations.map(c => note(`Компенсация ${rub(c.amount_rub)} · ${c.reason}`)).join('')}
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
          <td class="${slot?.closed ? 'os-error' : ''}">${slot ? slot.counter_used + '/' + slot.counter_cap : '—'}</td>
          <td>${slot ? slot.shelf_used + '/' + c.shelf_cells : '—'}</td>
          <td>${[...orders].map(([id, n]) => link(n, 'plan', id)).join(' ') || '—'}</td>
        </tr>`;
      }).join('');
      return `<section>${heading(c.name + ' · стойка ' + c.counter)}
        ${row(c.accepting ? 'Принимает заказы' : 'Приём закрыт',
          link('Доля предзаказа ' + Math.round(c.preorder_share * 100) + '%', 'share', c.cafe_id))}
        ${c.windows.flatMap(w => w.over_limit.map(text => `<p class="os-error">${time(w.starts_at)} · ${esc(text)}</p>`)).join('')}
        ${shifts ? `<table class="os-table"><thead><tr><th>Время</th><th>Повара, мин</th><th>Стойка</th><th>Ячейки</th><th>Заказ</th></tr></thead>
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
    return `<p><strong>${run.done} из ${run.total} · к ${time(run.wanted_at)}</strong></p>
      ${data.text ? note(data.text) : ''}${run.note ? note(run.note) : ''}
      ${(data.attempts || []).map(a => row(
        `${a.attempt}. ${esc(outcome[a.outcome])} ${a.offered ? '· ' + time(a.offered) : ''}`,
        a.number ? '№ ' + a.number + ' · этаж ' + a.floor : '—')).join('')}`;
  }
  const views = {
    kitchen: { path: '/kitchen/queue', view: kitchen },
    pickup: { path: '/pickup/queue', view: pickupQueue, form: pickupForm },
    menu: { path: '/kitchen/menu', view: menu },
    board: { view: board },
    admin: { path: '/admin/tasks', view: taskList, form: adminForm },
    load: { path: '/admin/load', view: load },
    demo: { path: '/demo/rush', view: rush, form: demoForm },
  };
  let lastMarkup = '';
  async function refresh() {
    if (!cafe || loading || dialog.open || signal.aborted) return;
    loading = true;
    const run = ++version;
    const { path, view } = views[section];
    try {
      const res = await api(path || '/board/' + enc(cafe), { account });
      if (run !== version || signal.aborted) return;
      if (res.server_now) updateClock(res);
      data = res;
      const markup = view(res);
      if (markup !== lastMarkup) {
        const list = el('[data-list]');
        const focus = list.contains(document.activeElement) ? document.activeElement.dataset : null;
        list.innerHTML = markup;
        if (focus) [...list.querySelectorAll('button')].find(
          b => b.dataset.op === focus.op && b.dataset.value === focus.value
        )?.focus({ preventScroll: true });
        lastMarkup = markup;
      }
    } catch (error) {
      if (run === version && !signal.aborted) {
        if (!lastMarkup) el('[data-list]').textContent = 'Не удалось получить данные.';
        notify(error.message, true);
      }
    } finally { if (run === version) loading = false; }
  }

  function openSection(next) {
    version++;
    section = next;
    loading = false;
    lastMarkup = '';
    ticket = found = data = pending = null;
    account = roles[next] ? roles[next] + '-' + cafe : person;
    notify('');
    select.hidden = next === 'load' || next === 'demo';
    for (const b of page.querySelectorAll('.os-tab')) b.setAttribute('aria-pressed', b.dataset.value === next);
    content.innerHTML = views[next].form?.() || '<div data-list></div>';
    el('[data-list]').textContent = 'Загрузка…';
    if (next === 'pickup' && matchMedia('(pointer: fine)').matches) el('[name="code"]').focus({ preventScroll: true });
    refresh();
  }

  async function init() {
    const res = await api('/cafes', { account: person });
    if (signal.aborted) return;
    if (!res.cafes.length) throw new Error('В этом корпусе нет доступных кафе.');
    updateClock(res);
    select.innerHTML = res.cafes.map(c =>
      `<option value="${esc(c.id)}">${esc(c.name)} · стойка ${esc(c.counter)}</option>`).join('');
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
    dialog.returnValue = '';
    dialog.showModal();
    return new Promise(resolve => {
      dialog.onclose = () => resolve(dialog.returnValue === 'ok' ? Object.fromEntries(new FormData(promptForm)) : null);
    });
  }

  function post(path, body, method = 'POST') {
    // Ключ сохраняется при повторе запроса, если соединение разорвалось до ответа.
    const action = JSON.stringify([account, path, body]);
    if (pending?.action !== action) pending = { action, key: crypto.randomUUID() };
    return api(path, { account, body, method, idempotent: method === 'POST' ? pending.key : false })
      .then(result => { pending = null; return result; }, error => {
        if (error.status && error.status < 500) pending = null;
        throw error;
      });
  }
  async function find(number) {
    const result = el('[data-result]');
    result.replaceChildren();
    found = null;
    const order = await api('/admin/orders?number=' + enc(number), { account });
    if (signal.aborted) return;
    found = order;
    result.innerHTML = adminResult(order);
  }
  async function scan(body) {
    ticket = null;
    const result = el('[data-result]');
    result.replaceChildren();
    const card = await api('/pickup/scan', { account, method: 'POST', body });
    if (signal.aborted) return;
    ticket = { card, body };
    result.innerHTML = scanResult(card);
    page.querySelectorAll('form[data-form]').forEach(f => f.reset());
  }

  // Камера работает только пока открыт диалог кассира. В API уходит текст QR.
  async function readQr() {
    const reader = new BarcodeDetector({ formats: ['qr_code'] });
    const closed = ask('Покажите QR-код заказа', '<video muted playsinline aria-label="Сканер"></video>', null);
    const video = el('dialog video');
    let active = true;
    const stop = stream => stream?.getTracks().forEach(t => t.stop());
    const visible = () => active && dialog.open && !signal.aborted && !root.closest('[inert]') && !document.hidden;
    async function read() {
      const stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: 'environment'}, audio: false});
      if (!visible()) return stop(stream);
      video.srcObject = stream;
      await video.play();
      while (visible()) {
        const [hit] = await reader.detect(video);
        if (hit?.rawValue && visible()) return hit.rawValue;
        await new Promise(resolve => setTimeout(resolve, 180));
      }
    }
    try {
      return await Promise.race([closed.then(() => null), read()]);
    } catch {
      throw new Error('Не удалось прочитать QR. Введите номер заказа и код из 6 цифр.');
    } finally {
      active = false;
      stop(video.srcObject);
      video.srcObject = null;
      if (dialog.open) dialog.close();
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
        return 'Заказов в партии — ' + res.started.length;
      }
      case 'set-aside': case 'start': case 'ready': case 'delay': case 'unready': {
        const res = await post(kitchenOrder + '/' + op);
        return '№ ' + res.number + ' · ' + (op === 'set-aside' ? 'Позиции отложены' : states[res.status]);
      }
      case 'shortage': {
        const [id, item] = value.split('/');
        const order = Object.values(data.columns).flat().find(o => o.order_id === Number(id));
        const dish = order.items.find(i => i.item_id === Number(item));
        const result = await ask('Не хватает блюда · № ' + order.number,
          `<label>${esc(dish.name)} · сколько порций не хватает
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
      case 'stock': case 'quota': case 'sold-out': {
        const item = data.items.find(i => i.dish_id === value);
        if (op === 'sold-out') {
          if (!await ask('Закончилось блюдо «' + item.name + '»?',
            note('Блюдо исчезнет из продажи. В уже оплаченных заказах до начала готовки возможны отмены с возвратом.'), 'Подтвердить', true)) return;
          const result = await post(menuItem + '/unavailable');
          return `Уведомлено студентов — ${result.asked.length}. Отменено заказов — ${result.cancelled.length}.`;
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
      case 'fullscreen':
        if (document.fullscreenElement) return document.exitFullscreen();
        return el('[data-list]').requestFullscreen();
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
        const result = await ask(current.name, `<label>Доля предзаказа, %<input type="number" name="share" min="1" max="100"
          value="${Math.round(current.preorder_share * 100)}" required></label>${note('Изменятся только будущие интервалы.')}`, 'Сохранить');
        if (!result) return;
        await post('/admin/cafes/' + enc(value), { preorder_share: Number(result.share) / 100 }, 'PATCH');
        return 'Доля изменена';
      }
      case 'plan': {
        const res = await api('/admin/orders/' + enc(value) + '/plan', { account });
        if (signal.aborted) return;
        await ask('Заказ № ' + res.number, `<strong>Выдача ${interval(res)}</strong>` +
          res.segments.map(s => row(esc(s.dish) + ' · повар ' + s.lane, time(s.starts_at) + '–' + time(s.ends_at))).join(''), null);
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
    notify('');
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
  const timer = setInterval(() => {
    if (!busy && !document.hidden && !root.closest('[inert]')) refresh();
  }, 4000);
  return () => {
    scope.abort();
    clearInterval(timer);
    clearTimeout(messageTimeout);
    if (dialog.open) dialog.close();
    ticket = pending = null;
    page.remove();
  };
}
