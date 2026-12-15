import { renderStaffOrders } from './order-staff.js';
import { renderTicket } from './order-ticket.js';
import { renderMenu } from './order-menu.js';

export function orderApi(campusId, token) {
  const base = '/api/preorder/' + encodeURIComponent(campusId) + '/api/v1';
  return async (path, { account = 'student-1', method, body, idempotent } = {}) => {
    const headers = { 'X-Food-Account': account };
    if (token) headers.Authorization = 'Bearer ' + token;
    if (idempotent) headers['Idempotency-Key'] = idempotent === true ? crypto.randomUUID() : idempotent;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let response, data;
    try {
      response = await fetch(base + path, {
        method: method || (body === undefined ? 'GET' : 'POST'),
        headers, body: JSON.stringify(body), cache: 'no-store',
      });
      if (response.status === 204) return null;
      data = await response.json();
    } catch {
      throw new Error('Нет ответа от сервера. Проверьте подключение и повторите попытку.');
    }
    if (!response.ok) {
      const detail = typeof data.detail === 'string' ? data.detail : null;
      const error = new Error(data.error?.message || detail || 'Не удалось выполнить запрос. Проверьте данные.');
      throw Object.assign(error, { code: data.error?.code, status: response.status, body: data });
    }
    return data;
  };
}

export function renderOrder(root, { campus, staff, escapeText, token, testTools = false, account }) {
  const context = { campus, testTools, account, escapeText, api: orderApi(campus.id, token) };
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
  menu();
  return () => dispose?.();
}
