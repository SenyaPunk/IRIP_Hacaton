import { renderStaffOrders } from './order-staff.js?v=10';
import { renderTicket } from './order-ticket.js?v=10';
import { renderMenu } from './order-menu.js?v=15';
import { watchOrders } from './android-orders.js?v=1';
import { foodText } from './food-labels.js';

export function orderApi(campusId, token, expected) {
  const base = '/api/preorder/' + encodeURIComponent(campusId) + '/api/v1';
  return async (path, { account = 'student-1', method, body, idempotent } = {}) => {
    const headers = { 'X-Food-Account': account };
    if (expected && account === 'student-1') headers['X-Expected-Account'] = expected;
    if (token) headers.Authorization = 'Bearer ' + token;
    if (idempotent) headers['Idempotency-Key'] = idempotent === true ? crypto.randomUUID() : idempotent;
    // Фото блюда уходит как есть, остальные тела запросов - JSON.
    const raw = typeof Blob !== 'undefined' && body instanceof Blob;
    if (body !== undefined) headers['Content-Type'] = raw ? body.type || 'application/octet-stream' : 'application/json';
    let response, data;
    try {
      response = await fetch(base + path, {
        method: method || (body === undefined ? 'GET' : 'POST'),
        headers, body: raw ? body : JSON.stringify(body), cache: 'no-store',
      });
      if (response.status === 204) return null;
      data = await response.json();
    } catch {
      throw new Error('Нет ответа от сервера. Проверьте подключение и повторите попытку.');
    }
    if (response.status === 401 && expected?.startsWith('user-')) location.reload();
    if (!response.ok) {
      const detail = typeof data.detail === 'string' ? data.detail : null;
      let message = foodText(data.error?.message || detail || 'Не удалось выполнить запрос. Проверьте данные.');
      if (campusId === 'v78' && data.error?.code === 'wrong_cafe') message = message.replace(/, стойка [АБ](?=\.|$)/, '');
      const error = new Error(message);
      throw Object.assign(error, { code: data.error?.code, status: response.status, body: data });
    }
    if (campusId === 'v78' && account === 'student-1' && /^\/orders(?:\/\d+)?$/.test(path)) {
      watchOrders(expected, data);
    }
    return data;
  };
}

export function renderOrder(root, { campus, staff, escapeText, token, testTools = false, account, openHistory = false, onReady }) {
  const context = { campus, testTools, account, escapeText, token, api: orderApi(campus.id, token, account) };
  if (staff) return renderStaffOrders(root, { ...context, onReady });

  const main = root.closest('main');
  const scrollRoot = () => getComputedStyle(main).overflowY === 'visible' ? document.scrollingElement : main;

  // Меню живёт всё время: «К меню» из заказов открывает его сразу, с той же корзиной и прокруткой.
  // Экран заказов показываем, когда в нём уже есть данные, - без вспышки «Загружаем…».
  let menuHost = null, menuDispose = null, ticketHost = null, ticketDispose = null, reveal, menuScroll = null;
  function show(host) {
    clearTimeout(reveal);
    const scroller = scrollRoot();
    if (menuHost && !menuHost.hidden && host !== menuHost) menuScroll = scroller.scrollTop;
    for (const child of root.children) child.hidden = child !== host;
    if (host === menuHost && menuScroll !== null) scroller.scrollTop = menuScroll;
    else if (root.getBoundingClientRect().top < 0) scroller.scrollTop = 0;
    if (host === menuHost) menuScroll = null;
  }
  function closeTicket() {
    clearTimeout(reveal);
    ticketDispose?.();
    ticketHost?.remove();
    ticketDispose = ticketHost = null;
  }
  function menu(repeat) {
    closeTicket();
    if (menuHost && !repeat) {
      show(menuHost);
      menuDispose.resume?.();
      return;
    }
    menuDispose?.();
    menuHost?.remove();
    menuScroll = null;
    menuHost = document.createElement('div');
    root.append(menuHost);
    menuDispose = renderMenu(menuHost, { ...context, repeat, ticket, onReady, scrollRoot });
    show(menuHost);
  }
  function ticket(order) {
    closeTicket();
    const host = ticketHost = document.createElement('div');
    host.hidden = true;
    root.append(host);
    const ready = () => { if (ticketHost === host && host.hidden) show(host); };
    ticketDispose = renderTicket(host, { ...context, order, back: () => menu(), repeat: menu, onReady: ready });
    reveal = setTimeout(ready, order ? 0 : 400);
  }
  menu();
  if (openHistory) ticket();
  return () => {
    closeTicket();
    menuDispose?.();
  };
}
