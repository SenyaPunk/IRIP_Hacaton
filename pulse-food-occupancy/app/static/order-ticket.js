import { qrDataURL } from './order-qr.js';
import { enablePush, pushState, pushText } from './push.js';
import { isAndroidApp, androidPush, enableAndroidPush } from './android-orders.js?v=1';
import { orderSelect } from './order-select.js?v=2';
import { morph } from './morph.js';
import { foodText, pickupPlace } from './food-labels.js';

const dates = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long', timeZone: 'Europe/Moscow' });
const times = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Moscow' });
const time = iso => times.format(new Date(iso));
const day = iso => dates.format(new Date(iso));
const rub = n => Number(n).toLocaleString('ru-RU') + ' ₽';
const active = ['awaiting_payment', 'paid', 'awaiting_decision', 'cooking', 'ready'];
const statuses = {
  awaiting_payment: 'Ждёт оплаты', paid: 'Принят', awaiting_decision: 'Нужен ответ', cooking: 'Готовится',
  ready: 'Готов', issued: 'Выдан', expired: 'Не оплачен', cancelled: 'Отменён', not_picked_up: 'Не забран',
};
const methods = { sbp: 'СБП', card: 'Банковская карта', saved_card: 'Сохранённая карта' };
const paymentState = { pending: 'В обработке', succeeded: 'Оплачено', canceled: 'Отказ банка' };
const refundState = { pending: 'Ожидается возврат', succeeded: 'Возвращено', canceled: 'Возврат отклонён' };
const receipts = { demo: 'Чек оплаты', prepayment: 'Чек предоплаты', full_payment: 'Чек оплаты', refund: 'Чек возврата' };
const arrow = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
const when = o => `${day(o.order_date)}, ${time(o.pickup_from)}-${time(o.pickup_to)}`;
const isPending = o => o.payment_pending || o.payments?.some(p => p.status === 'pending');

function countdown(ms) {
  const seconds = Math.max(0, Math.ceil(ms / 1000));
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

// Сервер отдаёт секреты только в ответ на оформление или перевыпуск. Билеты
// разных корпусов разделены, даже когда номера и первичные ключи совпадают.
export function ticketStore(campus, account) {
  if (!account) throw new Error('Для просмотра заказа требуется профиль.');
  const prefix = `pulse_pickup:${campus.id}:${account}:`;
  const memory = new Map();
  const personal = account.startsWith('user-');
  function get(id) {
    let ticket = memory.get(id);
    if (personal) return ticket;
    try {
      const saved = JSON.parse(localStorage.getItem(prefix + id));
      if (saved && Number.isSafeInteger(id) && saved.order_id === id && Number.isSafeInteger(saved.number)
          && Number.isInteger(saved.ticket_version) && /^PF1[A-Z2-7]{26}$/.test(saved.pickup_token)
          && /^\d{6}$/.test(saved.short_code) && [saved.pickup_from, saved.pickup_to, saved.order_date]
            .every(v => Number.isFinite(Date.parse(v))) && (saved.paid === undefined || typeof saved.paid === 'boolean')
          && (!ticket || ticket.ticket_version <= saved.ticket_version)) {
        ticket = saved;
      }
    } catch { /* При запрете хранилища код останется в открытом разделе. */ }
    return ticket;
  }
  function save(order, code) {
    const old = get(order.order_id);
    if (old && old.ticket_version > code.ticket_version) return false;
    const { order_id, number, order_date, floor, counter, pickup_from, pickup_to, cafe_id, cafe_name } = order;
    const { short_code, pickup_token, ticket_version } = code;
    // QR-код показываем только после оплаты: без сети решаем по последнему известному статусу.
    const paid = order.status ? order.status !== 'awaiting_payment' : old?.paid !== false;
    const ticket = { order_id, number, order_date, floor, counter, pickup_from, pickup_to, cafe_id, cafe_name,
      short_code, pickup_token, ticket_version, paid };
    memory.set(order_id, ticket);
    if (personal) return true;
    try {
      localStorage.setItem(prefix + order_id, JSON.stringify(ticket));
      return true;
    } catch { return false; }
  }
  function remove(id) {
    memory.delete(id);
    if (personal) return;
    try { localStorage.removeItem(prefix + id); } catch { /* Хранилище недоступно. */ }
  }
  function list() {
    if (personal) return [...memory.values()];
    const ids = new Set(memory.keys());
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        if (key?.startsWith(prefix)) ids.add(Number(key.slice(prefix.length)));
      }
    } catch { /* Только билеты текущего сеанса. */ }
    return [...ids].map(get).filter(Boolean);
  }
  return { get, save, remove, list };
}

function answerLabel(choice, decision) {
  const amount = decision.amount_rub ? ' ' + rub(decision.amount_rub) : '';
  switch (choice) {
    case 'reschedule': return 'Перенести на ' + time(decision.proposed_pickup_from);
    case 'refund': return 'Вернуть' + (amount || ' деньги');
    case 'keep': return 'Оставить оба заказа';
    case 'cancel': return 'Отменить заказ';
    case 'without_item': return 'Забрать остальное' + (amount ? ' и вернуть' + amount : '');
    default: return choice;
  }
}

export function saveTicket(campus, order, account) {
  return ticketStore(campus, account).save(order, order);
}

export function renderTicket(root, { api, campus, testTools, escapeText: esc, order, back, onChange, repeat, account, onReady }) {
  const tickets = ticketStore(campus, account);
  // «Юник, этаж 1», «Панадас-кафе, этаж 1, стойка В»; у старых билетов названия нет.
  const where = o => pickupPlace(o, campus.id).address;
  const keys = new Map();
  let qr, qrFailed;
  let current = order ?? null;
  let list = null, savedMethods = [], receiptsOnly = false;
  let saved = true, showCode = false, bank = null, confirm = '', busy = false, offline = false, push = 'checking';
  let selectedMethod = 'sbp', error = '', info = '', codeError = '';
  let closed = false, revision = 0, pendingRead = false;
  let now = () => Date.now();
  function syncClock(data) {
    if (!data.server_now) return;
    const stamp = performance.now(), start = Date.parse(data.server_now);
    now = () => start + (performance.now() - stamp) * (data.clock_speed ?? 1);
  }
  if (order) {
    syncClock(order);
    if (order.pickup_token) saved = tickets.save(order, order);
  }

  const btn = (action, label, cls = 'btn') =>
    `<button type="button" class="${cls}" data-ticket="${action}">${label}</button>`;

  function lines(items) {
    return items.map(i => `<div class="ot-line${i.state && i.state !== 'active' ? ' ot-removed' : ''}">
      <span>${esc(i.name)}${i.halal ? ' (халяль)' : ''} × ${i.qty}</span>
      ${i.price_rub == null ? '' : `<span>${rub(i.qty * i.price_rub)}</span>`}</div>`).join('');
  }
  let openReceipts = new Set();
  function receipt(r, o) {
    return `<details data-receipt="${r.receipt_id}" ${openReceipts.has(String(r.receipt_id)) ? 'open' : ''}>
      <summary>${receipts[r.kind] || 'Чек'} № ${r.receipt_id} / ${rub(r.amount_rub)}</summary>
      <p class="ot-muted">Заказ № ${o.number} / ${day(o.order_date)}${r.demo ? ' / Учебный чек' : ''}</p>
      ${lines(r.items)}
      <div class="ot-line ot-total"><strong>${r.kind === 'refund' ? 'Возвращено' : 'Итого'}</strong>
        <strong>${rub(r.amount_rub)}</strong></div>
    </details>`;
  }
  function badge(status) {
    return statuses[status] ? `<span class="badge ot-${status}">${statuses[status]}</span>` : '';
  }
  function history() {
    if (!list) return '<p class="ot-muted" role="status">Загружаем заказы…</p>';
    if (receiptsOnly) {
      const all = list.flatMap(o => (o.receipts || []).map(r => receipt(r, o)));
      return all.length ? all.join('') : '<p class="ot-muted">Чек появится после оплаты заказа.</p>';
    }
    if (!list.length) return `<p class="ot-muted">${offline ? 'Сохранённых кодов нет.' : 'В этом корпусе пока нет заказов.'}</p>`;
    return list.map(o => `<div class="ot-history">
      <button type="button" data-ticket="open:${o.order_id}">
        <span class="ot-history-info">
          <span class="ot-actions"><strong>№ ${o.number}</strong> ${badge(o.status)}</span>
          <span>${when(o)} / ${esc(where(o))}</span>
          <span class="ot-muted">${(o.items || []).map(i => esc(i.name) + ' × ' + i.qty).join(', ')}</span>
          ${o.payment_pending ? '<span class="ot-muted">Платёж в обработке</span>' : ''}
        </span>
        ${o.total_rub != null ? `<strong>${rub(o.total_rub)}</strong>` : ''}${arrow('next')}
      </button>
      ${!o.active && repeat && o.items?.some(i => i.state === 'active')
        ? btn('repeat:' + o.order_id, 'Повторить', 'link') : ''}
    </div>`).join('');
  }

  function payment(o) {
    if (o.status !== 'awaiting_payment') return '';
    const pending = isPending(o);
    const options = [['sbp', methods.sbp], ['card', methods.card],
      ...savedMethods.map(m => ['saved_card:' + m.id, m.title])];
    return `<section class="ot-block ot-pay">
      <div class="ot-line"><h3>Оплатить до ${time(o.pay_by)}</h3><strong data-time="pay"></strong></div>
      <p class="ot-muted">Деньги не списываются.</p>
      ${bank ? `<p>${methods[bank.method]} / ${rub(bank.amount_rub)}</p>
        ${btn('bank:success', 'Подтвердить оплату', 'btn primary')}
        ${testTools ? `<div class="ot-actions">${btn('bank:fail', 'Отказ банка')}${btn('bank:delay', 'Задержка платежа')}</div>` : ''}
        ${btn('methods', 'Сменить способ оплаты', 'link')}` :
        `${pending ? '<p>Банк ещё может подтвердить платёж.</p>' : ''}
        <div data-island="method"><select aria-label="Способ оплаты" data-method></select></div>
        ${btn('pay', `Оплатить ${rub(o.total_rub)}`, 'btn primary')}`}
    </section>`;
  }
  function decision(d) {
    if (!d) return '';
    return `<section class="ot-block ot-decision">
      <h3>${esc(foodText(d.text))}</h3>
      <p class="ot-muted">На ответ осталось <strong data-time="answer"></strong>.
        ${d.default_choice ? `Без ответа выберем «${esc(answerLabel(d.default_choice, d))}».` : ''}</p>
      ${d.choices.map((choice, i) => btn('answer:' + choice, esc(answerLabel(choice, d)), i ? 'btn' : 'btn primary')).join('')}
    </section>`;
  }
  function pickup(o) {
    if (o.status && !active.includes(o.status)) return '';
    const ticket = tickets.get(o.order_id);
    if (o.status ? o.status === 'awaiting_payment' : ticket?.paid === false) return `<section class="ot-block ot-pickup">
      <h3>Выдача заказа № ${o.number}</h3>
      <p class="ot-muted">QR-код для получения появится после оплаты.</p>
      ${notice(o)}
    </section>`;
    const available = ticket && ticket.ticket_version === o.ticket_version;
    const failed = available && qrFailed === ticket.pickup_token;
    return `<section class="ot-block ot-pickup">
      ${available ? `<h3>Выдача заказа № ${o.number}</h3>
        ${failed ? '' : `<img class="ot-qr" width="188" height="188" ${qr?.token === ticket.pickup_token ? `src="${qr.url}"` : ''}
          alt="QR-код для получения заказа № ${o.number}">`}
        <p>${failed ? 'QR-код недоступен. Назовите номер заказа и шестизначный код.'
          : o.status === 'ready' ? 'Покажите QR-код при получении' : 'Код действует, когда заказ готов'}</p>
        ${!saved ? '<p class="ot-warning">Не удалось сохранить код на устройстве. Запишите номер и код заказа.</p>' : ''}
        ${showCode ? `<strong class="ot-number">${esc(ticket.short_code)}</strong>` : ''}
        ${btn('code', showCode ? 'Скрыть код' : 'Показать код')}` :
        offline ? '<p>Чтобы загрузить код, подключитесь к сети.</p>' :
        codeError ? `<p role="alert">${esc(codeError)}</p>${btn('retry-code', 'Повторить', 'link')}` :
        '<p role="status">Загружаем код выдачи…</p>'}
      ${notice(o)}
    </section>`;
  }
  // Уведомление на экран блокировки, пока заказ готовится: можно убрать телефон.
  function notice(o) {
    if (offline || !['paid', 'cooking', 'awaiting_decision'].includes(o.status)) return '';
    if (push === 'checking' || push === 'no-key') return '';
    if (push === 'on') return '<p class="ot-push ot-push-on">Уведомления включены</p>';
    if (push !== 'off') return `<p class="ot-push">${esc(pushText[push])}</p>`;
    return `<div class="ot-push"><p>Пришлём уведомление, когда заказ будет готов, даже при заблокированном экране.</p>
      ${btn('push', 'Включить уведомления')}</div>`;
  }
  function summary(o) {
    const canCancel = ['awaiting_payment', 'paid', 'awaiting_decision'].includes(o.status);
    const extraTime = o.status === 'cooking' && o.cancel_until && Date.parse(o.cancel_until) > now();
    const paid = o.payments?.some(p => p.status === 'succeeded');
    const actions = (canCancel || extraTime) && !offline;
    return `<section class="ot-block">
      <div class="ot-line" role="status"><h3>Заказ № ${o.number}</h3>${badge(o.status)}</div>
      <div><strong class="ot-window">${when(o)}</strong><p>${esc(campus.code)}, ${esc(where(o))}</p></div>
      ${o.items ? `<div>${lines(o.items)}
        <div class="ot-line ot-total"><strong>Итого</strong><strong>${rub(o.total_rub)}</strong></div></div>` : ''}
      ${(o.payments || []).map(p => `<div class="ot-muted">
        ${methods[p.method]} / ${paymentState[p.status]} / ${rub(p.amount_rub)}
        ${p.refunds.map(r => `<p>${refundState[r.status]} / ${rub(r.amount_rub)}</p>`).join('')}</div>`).join('')}
      ${o.receipts?.length ? `<div>${o.receipts.map(r => receipt(r, o)).join('')}</div>` : ''}
      ${actions ? `<div class="ot-cancel">
        ${extraTime ? `<p>Кухня задерживается. Заказ можно отменить до ${time(o.cancel_until)}.</p>` : ''}
        ${confirm === 'cancel' ? `<p>Отменить заказ № ${o.number}?</p>
          <div class="ot-actions">${btn('cancel', paid ? 'Отменить и вернуть деньги' : 'Да, отменить', 'btn ot-danger')}
          ${btn('dismiss', 'Оставить заказ')}</div>` : btn('ask-cancel', 'Отменить заказ', 'ot-danger') }
      </div>` : ''}
    </section>`;
  }
  function detail(o) {
    const canPickUp = !o.status || active.includes(o.status);
    const actions = offline ? '' : decision(o.decision) + payment(o);
    return `<div class="ot-grid${canPickUp ? '' : ' ot-finished'}">
      ${actions ? '<div class="ot-main">' + actions + '</div>' : ''}
      <div class="ot-summary">${summary(o)}</div>
      ${canPickUp ? `<div class="ot-pass">${pickup(o)}</div>` : ''}
    </div>`;
  }

  async function drawQR(img, o) {
    const ticket = tickets.get(o.order_id);
    if (!ticket) return;
    try {
      if (qr?.token !== ticket.pickup_token) qr = { token: ticket.pickup_token, url: await qrDataURL(ticket.pickup_token) };
      if (closed || !root.contains(img)) return;
      img.src = qr.url;
    } catch {
      // Ошибка остаётся в разметке: следующие обновления экрана не возвращают пустую картинку.
      qrFailed = ticket.pickup_token;
      if (!closed) draw();
    }
  }

  function tick() {
    if (!current) return;
    const timer = root.querySelector('[data-time="pay"]');
    if (timer) {
      const left = Date.parse(current.pay_by) - now();
      timer.textContent = left > 0 ? countdown(left) : isPending(current) ? 'Проверяем платёж' : 'Время вышло';
      const pay = root.querySelector('[data-ticket="pay"]');
      if (pay) pay.disabled = left <= 0 || busy;
    }
    const answer = root.querySelector('[data-time="answer"]');
    if (answer) {
      const left = Date.parse(current.decision.expires_at) - now();
      answer.textContent = countdown(left);
      for (const button of root.querySelectorAll('.ot-decision button')) button.disabled = left <= 0 || busy;
    }
    if (current.status === 'cooking' && current.cancel_until && Date.parse(current.cancel_until) <= now())
      root.querySelector('.ot-cancel')?.remove();
  }

  function draw() {
    if (closed) return;
    const focus = root.contains(document.activeElement) ? document.activeElement.dataset.ticket : null;
    openReceipts = new Set(Array.from(root.querySelectorAll('[data-receipt][open]'), el => el.dataset.receipt));
    const title = current ? 'Мой заказ' : receiptsOnly ? 'Чеки' : 'Мои заказы';
    // Меняется только то, что изменилось: QR-код, список оплаты и фокус остаются на месте.
    morph(root, `<section class="ot-view">
      <div class="ot-head">
        ${btn('back', arrow('back') + 'К меню', 'link')}
        <h2>${title}</h2>
        ${current || receiptsOnly ? btn('list', 'Мои заказы', 'link') : btn('receipts', 'Чеки', 'link')}
      </div>
      ${offline ? '<p class="ot-muted" role="status">Нет связи. Показываем сохранённые данные. Статус обновится при подключении.</p>' : ''}
      ${error ? `<p class="ot-warning" role="alert">${esc(error)}</p>` : ''}
      ${info ? `<p class="ot-muted" role="status">${esc(info)}</p>` : ''}
      ${current ? detail(current) : history()}
    </section>`);
    for (const button of root.querySelectorAll('[data-ticket]')) {
      if (busy) button.disabled = true;
      if (button.dataset.ticket === focus && document.activeElement !== button) button.focus({ preventScroll: true });
    }
    fillMethods();
    tick();
    const img = root.querySelector('.ot-qr');
    if (img) drawQR(img, current);
    if (current || list || offline) onReady?.();
  }
  function fillMethods() {
    const select = root.querySelector('[data-method]');
    if (!select) return;
    const options = [['sbp', methods.sbp], ['card', methods.card], ...savedMethods.map(m => ['saved_card:' + m.id, m.title])];
    const signature = JSON.stringify(options);
    if (select.signature !== signature) {
      select.signature = signature;
      select.replaceChildren(...options.map(([value, name]) => new Option(name, value)));
    }
    if (!options.some(([value]) => value === selectedMethod)) selectedMethod = options[0][0];
    select.value = selectedMethod;
    select.disabled = busy;
    orderSelect(select);
  }

  // Синхронизация по часам сервера важна и при ускорении демо. Тиканье таймера
  // и обновление состояния без изменений не перерисовывают QR-код или кнопки.
  // force: перерисовать и без изменений в заказе (после действия студента), но только один раз.
  async function refresh(force = false) {
    if (closed || busy || pendingRead) {
      if (force && !closed) draw();
      return;
    }
    const version = revision;
    pendingRead = true;
    try {
      const data = await api(current ? '/orders/' + current.order_id : '/orders');
      if (closed || version !== revision) return;
      syncClock(data);
      const { server_now, clock_speed, ...result } = data;
      const changed = JSON.stringify(current || list) !== JSON.stringify(current ? result : result.orders);
      const reconnect = offline;
      offline = false;
      if (current) {
        if (current.status !== result.status) {
          bank = null;
          confirm = info = '';
          onChange?.();
        }
        current = result;
      } else {
        list = data.orders;
      }
      for (const o of current ? [current] : list) {
        if (!active.includes(o.status) && !isPending(o)) tickets.remove(o.order_id);
        else if (changed) {
          const code = tickets.get(o.order_id);
          if (code?.ticket_version === o.ticket_version) {
            const ok = tickets.save(o, code);
            if (current) saved = ok;
          }
        }
      }
      if (changed || reconnect || force) draw();
      // Код выдачи не меняется. На другом устройстве показываем тот же код, загрузив его с сервера.
      const missing = current && active.includes(current.status) && current.status !== 'awaiting_payment'
        && tickets.get(current.order_id)?.ticket_version !== current.ticket_version;
      if (missing && !codeError) {
        try {
          const code = await api('/orders/' + current.order_id + '/pickup-token');
          if (closed || version !== revision) return;
          if (code.order_id !== current.order_id || code.ticket_version !== current.ticket_version) throw new Error('Некорректный код выдачи');
          saved = tickets.save(current, code);
        } catch (e) {
          if (closed || version !== revision) return;
          codeError = e.status === 409 ? e.message : 'Не удалось загрузить код выдачи.';
        }
        draw();
      }
    } catch (e) {
      if (closed || version !== revision) return;
      if (!e.status) {
        if (offline && (current || list)) {
          if (force) draw();
          return;
        }
        offline = true;
        if (!current && !list) list = tickets.list();
      } else {
        error = e.message;
        if (e.status === 404 && current) {
          tickets.remove(current.order_id);
          current = list = null;
        }
      }
      draw();
    } finally {
      if (version === revision) pendingRead = false;
    }
  }

  async function mutate(action, value) {
    const o = current, path = '/orders/' + o.order_id;
    const key = [path, action, value, selectedMethod, o.decision?.id, o.decision?.version].join('/');
    if (!keys.has(key)) keys.set(key, crypto.randomUUID());
    const post = (suffix, body) => api(path + suffix, { method: 'POST', body, idempotent: keys.get(key) });
    if (action === 'pay') {
      const [method, savedId] = selectedMethod.split(':');
      const data = await post('/payment', { method, saved_method_id: savedId ? Number(savedId) : null });
      syncClock(data);
      if (data.status === 'pending') {
        const operation = data.confirmation_url?.match(/^\/demo\/bank\/([a-z0-9-]+)$/i)?.[1];
        if (!operation || !data.demo) throw new Error('Не удалось открыть оплату. Попробуйте ещё раз.');
        bank = { ...data, operation };
      }
    } else if (action === 'bank') {
      await api('/demo/payments/' + bank.operation, { method: 'POST', body: { result: value } });
      bank = null;
      if (value === 'fail') error = 'Банк отклонил платёж. Попробуйте ещё раз.';
      if (value === 'delay') info = 'Банк обрабатывает платёж. Статус обновится автоматически.';
    } else if (action === 'cancel') {
      current = await post('/cancel');
      syncClock(current);
      tickets.remove(o.order_id);
    } else if (action === 'answer') {
      await post('/decisions/' + o.decision.id, { choice: value, version: o.decision.version });
    }
    keys.delete(key);
    if (!closed && action === 'cancel') onChange?.();
  }
  async function click(event) {
    const button = event.target.closest('[data-ticket]');
    if (!button || busy || closed) return;
    const [action, value] = button.dataset.ticket.split(':');
    if (action === 'back') return back();
    if (action === 'repeat') return repeat(list.find(o => o.order_id === Number(value)));
    if (action === 'open' || action === 'list' || action === 'receipts') {
      revision++;
      pendingRead = showCode = false;
      error = info = confirm = codeError = '';
      bank = null;
      current = action === 'open' ? list.find(o => o.order_id === Number(value)) : null;
      if (current) current = { ...current };
      if (offline && !current) list = tickets.list();
      receiptsOnly = action === 'receipts';
      draw();
      refresh();
      return;
    }
    if (action === 'push') {
      if (isAndroidApp) {
        enableAndroidPush();
        return;
      }
      button.disabled = true;
      try { push = await enablePush(api); } catch { error = 'Не удалось включить уведомления. Повторите попытку.'; }
      if (!closed) draw();
      return;
    }
    if (action === 'retry-code') {
      codeError = '';
      draw();
      return refresh();
    }
    if (action === 'code') showCode = !showCode;
    else if (action === 'methods') bank = null;
    else if (action === 'ask-cancel') confirm = 'cancel';
    else if (action === 'dismiss') confirm = '';
    else {
      revision++;
      pendingRead = false;
      busy = true;
      error = info = '';
      root.classList.add('ot-busy');
      for (const b of root.querySelectorAll('[data-ticket], [data-method], .order-select')) b.disabled = true;
      try { await mutate(action, value); }
      catch (e) { error = e.message || 'Не удалось сохранить изменения. Повторите попытку.'; }
      busy = false;
      confirm = '';
      // Ответ банка и свежий заказ показываем одним обновлением: блоки не догружаются по очереди.
      await refresh(true);
      root.classList.remove('ot-busy');
      return;
    }
    draw();
  }

  const control = new AbortController();
  const options = { signal: control.signal };
  root.addEventListener('click', click, options);
  root.addEventListener('change', e => {
    if (e.target.matches('[data-method]')) selectedMethod = e.target.value;
  }, options);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); }, options);
  window.addEventListener('online', () => refresh(), options);
  window.addEventListener('storage', e => {
    if (current && e.key?.endsWith(':' + current.order_id)) refresh();
  }, options);
  draw();
  refresh();
  if (isAndroidApp) {
    const updatePush = () => {
      push = androidPush;
      if (!closed && !busy) draw();
    };
    window.addEventListener('food-notifications', updatePush, options);
    updatePush();
  } else pushState(api).then(state => {
    push = state;
    if (!closed && !busy && state !== 'no-key') draw();
  });
  if (testTools) api('/me/payment-methods').then(data => {
    savedMethods = data.methods;
    if (savedMethods.length && current?.status === 'awaiting_payment' && !busy) draw();
  }).catch(() => {});
  const poll = setInterval(() => { if (!document.hidden && !root.closest('[inert]')) refresh(); }, 3000);
  const timer = setInterval(tick, 500);
  return () => {
    closed = true;
    control.abort();
    clearInterval(poll);
    clearInterval(timer);
  };
}
