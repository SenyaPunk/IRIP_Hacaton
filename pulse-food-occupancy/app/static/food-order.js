import { renderStaffOrders } from './order-staff.js?v=3';
import { renderTicket } from './order-ticket.js?v=3';
import { renderMenu } from './order-menu.js?v=4';
import { foodText } from './food-labels.js';

export function orderApi(campusId, token) {
  const base = '/api/preorder/' + encodeURIComponent(campusId) + '/api/v1';
  return async (path, { account = 'student-1', method, body, idempotent } = {}) => {
    const headers = { 'X-Food-Account': account };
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
    if (!response.ok) {
      const detail = typeof data.detail === 'string' ? data.detail : null;
      let message = foodText(data.error?.message || detail || 'Не удалось выполнить запрос. Проверьте данные.');
      if (campusId === 'v78' && data.error?.code === 'wrong_cafe') {
        message = message.replace(/, стойка [АБ](?=\.|$)/, '');
      }
      const error = new Error(message);
      throw Object.assign(error, { code: data.error?.code, status: response.status, body: data });
    }
    return data;
  };
}

export function renderOrder(root, { campus, staff, escapeText, token, testTools = false, account, openHistory }) {
  const context = { campus, testTools, account, escapeText, token, api: orderApi(campus.id, token) };
  if (staff) return renderStaffOrders(root, context);

  let dispose;
  function show(view, props) {
    dispose?.();
    const host = document.createElement('div');
    root.replaceChildren(host);
    dispose = view(host, { ...context, ...props });
    if (root.getBoundingClientRect().top < 0) window.scrollTo(0, 0);
  }
  const menu = repeat => show(renderMenu, { repeat, ticket });
  const ticket = order => show(renderTicket, { order, back: () => menu(), repeat: menu });
  if (openHistory) ticket();
  else menu();
  return () => dispose?.();
}
