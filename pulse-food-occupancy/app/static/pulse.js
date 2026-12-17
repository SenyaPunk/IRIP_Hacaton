import { setupAccount } from './account.js?v=1';
import { androidSession } from './android-orders.js?v=1';
import { time as clock, weekday } from './moscow-time.js';
import { foodAccess } from './food-access.js';
import { foodText, splitPlace } from './food-labels.js';
import { operatorClock } from './operator-clock.js';
import { morph } from './morph.js';
import { orderSelect } from './order-select.js?v=2';

const $ = id => document.getElementById(id);
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
const escapeText = text => String(text).replace(/[&<>]/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;'}[c]));
const pct = n => n.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + '%';
const plural = (n, one, few, many) => {
  const tens = n % 100, ones = n % 10;
  if (tens >= 11 && tens <= 14) return many;
  return ones === 1 ? one : ones >= 2 && ones <= 4 ? few : many;
};
function ago(seconds) {
  if (seconds < 60) return 'только что';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} мин назад`;
  const hours = Math.round(minutes / 60);
  return hours < 24 ? `${hours} ч назад` : 'давно';
}
const sessionEvent = 'pulse_food_session_changed';
const campusKey = 'pulse_food_campus';
const isFood = location.pathname === '/services/food';
const isWide = matchMedia('(min-width: 992px)');
const days = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
const state = {
  user: null, sessionReady: false, loginRequired: false, savedCampus: null, places: [], campuses: [], campus: null,
  testTools: false, operatorClock: false, account: null,
  focus: null, day: weekday(Date.now()), openHistory: false,
};

$('services').hidden = isFood;
$('food').hidden = $('foodCrumb').hidden = !isFood;
if (isFood) document.title = 'Питание / Пульс РТУ МИРЭА';
for (const button of document.querySelectorAll('[data-dismiss]')) {
  button.onclick = () => button.closest('dialog').close();
}
for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom)
      dialog.close();
  });
}

async function api(path, method = 'GET', body) {
  const headers = {};
  if (state.account && path.startsWith('preferences/')) headers['X-Expected-Account'] = state.account;
  if (body && !(body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, { method, headers, body });
  const result = await response.json().catch(() => ({
    detail: response.status === 413 ? 'Файл слишком большой.' : 'Сервер ответил с ошибкой. Повторите попытку.',
  }));
  if (!response.ok) {
    if (response.status === 401 && state.user) location.reload();
    const msg = typeof result.detail === 'string' ? result.detail : 'Проверьте введённые данные.';
    throw new Error(msg);
  }
  return result;
}

function sessionChanged() {
  androidSession();
  try { localStorage.setItem(sessionEvent, String(Date.now())); } catch { /* Сессия хранится в cookie. */ }
  location.reload();
}

const accountUI = setupAccount({ onChange: sessionChanged, onStaff: openStaff, isFood });
$('manage').onclick = openStaff;
window.addEventListener('storage', e => { if (e.key === sessionEvent) location.reload(); });
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });

function applySession(health) {
  if (state.sessionReady && state.account !== health.account) {
    androidSession();
    location.reload();
    return;
  }
  state.account = health.account;
  state.user = health.user;
  state.loginRequired = health.login_required;
  if (!state.sessionReady) androidSession(state.user?.role === 'student' ? state.account : '');
  state.sessionReady = true;
  accountUI.setUser(state.user);
  $('manage').hidden = state.user?.role !== 'staff';
}

let savingCampus = Promise.resolve();
function saveCampus(id) {
  state.savedCampus = id;
  if (!state.user) {
    try { localStorage.setItem(campusKey, id); } catch { /* Только текущая вкладка. */ }
    return;
  }
  savingCampus = savingCampus.then(() => api('preferences/campus', 'PUT', { campus: id })).catch(() => {
    $('error').textContent = 'Не удалось сохранить выбор корпуса. Проверьте подключение.';
    $('error').hidden = false;
  });
}

function segments(container, options, selected, pick) {
  container.replaceChildren(...options.map(([value, name]) => {
    const btn = document.createElement('button');
    btn.textContent = name;
    btn.setAttribute('aria-pressed', value === selected);
    btn.onclick = () => {
      for (const item of container.children) item.setAttribute('aria-pressed', item === btn);
      pick(value);
    };
    return btn;
  }));
}

const order = ['v78','s20','mp1'];
const rank = id => order.includes(id) ? order.indexOf(id) : order.length;
const campusPicker = $('campusPicker');
const campusButton = $('changeCampus');
const campusMenu = $('campusOptions');

function setCampusMenu(open) {
  campusMenu.hidden = !open;
  campusButton.setAttribute('aria-expanded', open);
}

function renderCampusMenu() {
  campusMenu.replaceChildren(...state.campuses.map(campus => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.tabIndex = -1;
    btn.value = campus.id;
    btn.setAttribute('role', 'menuitemradio');
    btn.textContent = campus.label;
    btn.onclick = () => {
      saveCampus(campus.id);
      selectCampus(campus);
      campusButton.focus();
    };
    return btn;
  }));
  campusPicker.hidden = false;
}

function selectCampus(campus) {
  const label = campus?.label || 'Выберите корпус';
  $('campusAddress').textContent = label;
  $('campusShort').textContent = campus?.code || 'Корпус';
  campusButton.title = campus ? 'Сменить корпус' : label;
  campusButton.setAttribute('aria-label', campus ? 'Сменить корпус, ' + label : label);
  for (const item of campusMenu.children) item.setAttribute('aria-checked', item.value === campus?.id);
  setCampusMenu(!campus);
  $('campusContent').hidden = !campus;
  if (!campus) {
    releaseOrder();
    state.campus = null;
    return;
  }
  if (state.campus !== campus.id) {
    const first = !state.campus;
    state.campus = campus.id;
    state.focus = null;
    ++forecastVersion;
    $('forecastDialog').close();
    // Карточки прошлого корпуса стоят на месте, пока не придут новые: страница не схлопывается.
    // График прошлого корпуса не показываем даже на время загрузки, но его место сохраняем.
    $('forecast').classList.add('switching');
    $('places').inert = true;
    $('places').setAttribute('aria-busy', 'true');
    if (first || !$('places').childElementCount) {
      $('places').removeAttribute('data-ids');
      $('places').textContent = 'Загружаем точки питания…';
    }
  }
  showFoodSection();
}

function restoreCampus() {
  // По ссылке с плитки или уведомления покажем заказы, сохранив обычный выбор корпуса.
  const url = new URL(location.href);
  if (url.hash === '#order' && url.searchParams.has('orders')) {
    const requested = url.searchParams.get('orders');
    const target = state.campuses.find(c => c.order_enabled && c.id === requested)
      || state.campuses.find(c => c.order_enabled && c.id === state.savedCampus)
      || state.campuses.find(c => c.order_enabled);
    url.searchParams.delete('orders');
    history.replaceState(history.state, '', url);
    if (target) {
      state.openHistory = true;
      return selectCampus(target);
    }
  }
  const saved = state.savedCampus;
  const campus = state.campuses.find(c => c.id === saved);
  if (saved && !campus) state.savedCampus = null;
  selectCampus(campus);
}

function currentlyOrdering() {
  return state.campus && location.hash === '#order';
}

function showFoodSection() {
  if (!state.campus) return;
  const campus = state.campuses.find(item => item.id === state.campus);
  const { enabled, ordering, redirect } = foodAccess(campus, location.hash);
  showTabs(enabled);
  $('orderPanel').hidden = !enabled;
  if (redirect) history.replaceState(history.state, '', '#occupancy');
  $('occupancyTab').setAttribute('aria-current', ordering ? 'false' : 'location');
  $('orderTab').setAttribute('aria-current', ordering ? 'location' : 'false');
  const pages = $('foodPages');
  const before = pages.offsetHeight;
  $('occupancyPanel').inert = ordering;
  $('orderPanel').inert = !ordering;
  followHeight(pages, before);
  if (!ordering) {
    state.openHistory = false;
    if (!enabled) {
      releaseOrder();
      $('orderPanel').replaceChildren();
    }
    refresh();
    if (isWide.matches && state.focus) loadForecast();
    // «Заказ еды» готовится заранее и не закрывается при уходе: вкладка открывается сразу.
    if (enabled) setTimeout(prepareOrder, 300);
    return;
  }

  ++refreshVersion;
  $('error').hidden = true;
  $('forecastDialog').close();
  prepareOrder();
}

// «Загруженность / Заказ еды» есть только в корпусах с заказом. При смене корпуса полоса вкладок
// плавно сворачивается или разворачивается: страница под ней не прыгает на 56px.
let tabsMotion, tabsDrawn = false;
function showTabs(show) {
  const tabs = $('foodSections');
  const first = !tabsDrawn;
  tabsDrawn = true;
  const shown = !tabs.hidden && !tabs.inert;
  if (show === shown) return;
  tabsMotion?.cancel();
  tabsMotion = null;
  tabs.hidden = false;
  tabs.inert = false;
  // Первый показ и скрытая страница - без анимации.
  if (first || !tabs.getClientRects().length || matchMedia('(prefers-reduced-motion: reduce)').matches) {
    tabs.hidden = !show;
    return;
  }
  const style = getComputedStyle(tabs);
  const open = { height: style.height, marginTop: style.marginTop, paddingTop: style.paddingTop,
    paddingBottom: style.paddingBottom, opacity: 1, overflow: 'hidden' };
  const closed = { height: '0px', marginTop: '0px', paddingTop: '0px', paddingBottom: '0px', opacity: 0, overflow: 'hidden' };
  tabs.inert = !show;
  const motion = tabsMotion = tabs.animate(show ? [closed, open] : [open, closed],
    { duration: 240, easing: 'cubic-bezier(.22,.7,.25,1)' });
  motion.onfinish = () => {
    if (tabsMotion !== motion) return;
    tabsMotion = null;
    tabs.inert = false;
    tabs.hidden = !show;
  };
}

// Высота страницы меняется вместе со сдвигом вкладок, а не скачком в начале.
function followHeight(element, before) {
  const after = element.offsetHeight;
  if (!before || before === after || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  element.animate([{ height: before + 'px' }, { height: after + 'px' }],
    { duration: 240, easing: 'cubic-bezier(.22,.7,.25,1)' });
}

// Прежний экран заказа остаётся, пока новый (другой корпус или вход сотрудника) не готов показаться.
let orderKey, disposeOrder, swapTimer, retired = [];
function releaseOrder() {
  orderKey = null;
  clearTimeout(swapTimer);
  for (const dispose of [...retired, disposeOrder]) dispose?.();
  retired = [];
  disposeOrder = null;
}

async function prepareOrder() {
  const campus = state.campuses.find(item => item.id === state.campus);
  if (!foodAccess(campus, location.hash).enabled) return;
  const staff = state.user?.role === 'staff';
  const key = [campus.id, staff, state.testTools, state.account, state.sessionReady].join(':');
  if (orderKey === key) return;
  orderKey = key;
  clearTimeout(swapTimer);
  if (disposeOrder) retired.push(disposeOrder);
  disposeOrder = null;
  const panel = $('orderPanel');
  const host = document.createElement('div');
  const swap = () => {
    clearTimeout(swapTimer);
    if (orderKey !== key || !host.isConnected || !host.hidden) return;
    for (const dispose of retired) dispose();
    retired = [];
    for (const child of [...panel.children]) if (child !== host) child.remove();
    const before = $('foodPages').offsetHeight;
    host.hidden = false;
    if (!panel.inert) followHeight($('foodPages'), before);
  };
  host.hidden = true;
  panel.append(host);
  if (panel.childElementCount === 1) {
    host.innerHTML = '<p class="hint block">Загружаем заказы…</p>';
    swap();
  }
  // Не читаем корзину и сохранённые коды до подтверждения текущей сессии.
  if (!staff && !state.account) {
    if (state.sessionReady && state.loginRequired) {
      host.innerHTML = `<section class="signinOrder">
        <h2>Войдите, чтобы заказать еду</h2>
        <p>Корзина и заказы будут доступны на всех ваших устройствах.</p>
        <button type="button" class="btn primary">Войти</button>
        <button type="button" class="link">Зарегистрироваться</button>
      </section>`;
      host.querySelector('.primary').onclick = () => accountUI.open();
      host.querySelector('.link').onclick = () => accountUI.open('register');
    }
    return swap();
  }
  try {
    const { renderOrder } = await import('./food-order.js?v=15');
    if (key === orderKey && host.isConnected) {
      host.replaceChildren();
      disposeOrder = renderOrder(host, { campus, staff, escapeText,
        testTools: state.testTools, account: state.account, openHistory: state.openHistory, onReady: swap });
      state.openHistory = false;
      swapTimer = setTimeout(swap, 1500);
    }
  } catch (error) {
    if (key !== orderKey || !host.isConnected) return;
    console.error(error);
    orderKey = null;
    host.innerHTML = '<p class="notice">Не удалось загрузить заказы. <button class="link">Повторить</button></p>';
    host.querySelector('button').onclick = prepareOrder;
    swap();
  }
}

function initFoodPaging() {
  const content = $('campusContent');
  const tabs = $('foodSections');
  let gesture;
  let suppressClick = false;

  function turnPage(direction) {
    if (tabs.hidden) return;
    const ordering = $('occupancyPanel').inert;
    if (direction > 0 && !ordering) location.hash = '#order';
    if (direction < 0 && ordering) location.hash = '#occupancy';
  }

  tabs.addEventListener('keydown', event => {
    if (tabs.hidden) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const tab = $(event.key === 'ArrowLeft' ? 'occupancyTab' : 'orderTab');
    tab.focus();
    tab.click();
  });

  function reset() {
    gesture = null;
    content.classList.remove('swiping');
    content.style.removeProperty('--position');
  }
  content.addEventListener('pointerdown', event => {
    reset();
    suppressClick = false;
    if (tabs.hidden) return;
    if (!event.isPrimary || event.button !== 0 || event.target.closest('.fm-groups, input, textarea, select, dialog, [contenteditable]')) return;
    gesture = {
      id: event.pointerId, x: event.clientX, y: event.clientY,
      page: Number($('occupancyPanel').inert), slider: tabs.contains(event.target),
    };
  });
  content.addEventListener('pointermove', event => {
    if (gesture?.id !== event.pointerId) return;
    if (tabs.hidden) return reset();
    if (!event.buttons && event.pointerType === 'mouse') return reset();
    const dx = event.clientX - gesture.x;
    const dy = event.clientY - gesture.y;
    if (!gesture.dragging) {
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
      if (Math.abs(dx) < Math.abs(dy) * 1.3) return reset();
      gesture.dragging = suppressClick = true;
      content.setPointerCapture(event.pointerId);
      content.classList.add('swiping');
    }
    // У ползунка путь вдвое короче, чем у экрана.
    const delta = dx * (gesture.slider ? 2 : -1) / content.clientWidth;
    if (gesture.page === 0 && delta > 0 && state.campus) prepareOrder();
    content.style.setProperty('--position', Math.max(0, Math.min(1, gesture.page + delta)));
  });
  content.addEventListener('pointerup', event => {
    if (gesture?.id !== event.pointerId) return;
    const dx = (event.clientX - gesture.x) * (gesture.slider ? 1 : -1);
    const threshold = Math.min(80, content.clientWidth * 0.14);
    if (gesture.dragging && Math.abs(dx) >= threshold) turnPage(dx);
    reset();
  });
  content.addEventListener('pointercancel', reset);
  content.addEventListener('lostpointercapture', event => {
    if (event.target === content) reset();
  });
  // Не открываем прогноз и не нажимаем ссылку в конце свайпа.
  content.addEventListener('click', event => {
    if (!suppressClick || !event.detail) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);

  // Тачпад присылает серию событий с инерцией. Переключаемся один раз за жест.
  let distance = 0, lastWheel = 0;
  content.addEventListener('wheel', event => {
    if (tabs.hidden || event.target.closest('.fm-groups')) return;
    if (event.ctrlKey || Math.abs(event.deltaX) <= Math.abs(event.deltaY) * 1.5) return;
    if (event.cancelable) event.preventDefault();
    if (event.timeStamp - lastWheel > 180) distance = 0;
    lastWheel = event.timeStamp;
    if (distance === null) return;
    distance += event.deltaX * (event.deltaMode === 0 ? 1 : 16);
    if (Math.abs(distance) < 48) return;
    turnPage(distance);
    distance = null;
  }, { passive: false });
}

campusButton.onclick = () => {
  setCampusMenu(campusMenu.hidden);
  if (!campusMenu.hidden) {
    const current = campusMenu.querySelector('[aria-checked=true]');
    (current || campusMenu.firstElementChild).focus();
  }
};
campusPicker.addEventListener('keydown', event => {
  const items = [...campusMenu.children];
  const index = items.indexOf(event.target);
  let next;
  switch (event.key) {
    case 'ArrowDown': next = (index + 1) % items.length; break;
    case 'ArrowUp': next = index <= 0 ? items.length - 1 : index - 1; break;
    case 'Home': next = 0; break;
    case 'End': next = items.length - 1; break;
    default: return;
  }
  event.preventDefault();
  setCampusMenu(true);
  items[next].focus();
});
function dismissCampusMenu(event) {
  if (!campusMenu.hidden && !campusPicker.contains(event.target)) setCampusMenu(false);
}
document.addEventListener('click', dismissCampusMenu);
document.addEventListener('focusin', dismissCampusMenu);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !campusMenu.hidden) {
    setCampusMenu(false);
    campusButton.focus();
  }
});

function sourceName(source = '', active = false) {
  if (source === 'live_simulator') return active ? 'Симулятор' : 'Симулятор остановлен';
  if (source.startsWith('live_device')) return active ? 'Камера устройства' : 'Камера устройства выключена';
  if (source.startsWith('live_')) return active ? 'Камера' : 'Камера остановлена';
  if (source === 'manual_test') return 'Ручной ввод';
  if (source.startsWith('media_')) return 'Фото или видео';
  return '';
}

// Камера очереди даёт отдельный замер даже без свежих данных о местах.
function queueLabel(c) {
  if (c.queue == null) return '';
  return c.queue === 0 ? 'Без очереди' : `Очередь ~${c.queue} ${plural(c.queue, 'человек', 'человека', 'человек')}`;
}

function placeNow(c) {
  if (c.stale) return `Последний замер в ${clock(c.updated_at)}: занято ${c.occupied} из ${c.capacity}`;
  return `Занято ${c.occupied} из ${c.capacity} / ${pct(c.occupancy_pct)}`;
}

// Название в базе связывает зал с предзаказом. Этаж выделяем только при показе: «Юник (1 этаж)».
function placeLabel({ name, location_hint: hint }) {
  const { name: place, floor } = splitPlace(name);
  hint = foodText(hint);
  if (!floor) {
    // «Столовая (корпус Б)»: корпус серым, как этаж у Юника.
    const [, short, building] = place.match(/^(.+?)\s*\((корпус [^()]+)\)$/i) || [];
    return { title: building ? `${escapeText(short)} <span class="placeFloor">(${escapeText(building)})</span>` : escapeText(place), hint };
  }
  const title = `${escapeText(place)} <span class="placeFloor">(${floor} этаж)</span>`;
  hint = hint.replace(`Холл ${floor} этажа, `, 'Холл ').replace(`Этаж ${floor}, `, '');
  return { title, hint: hint.charAt(0).toUpperCase() + hint.slice(1) };
}

function placeContent(c) {
  const { title, hint } = placeLabel(c);
  const queue = queueLabel(c);
  return `
    <span class="placeHead">
      <span class="placeText">
        <strong>${title}</strong>
        <small>${escapeText(hint)}</small>
      </span>
      <span class="badge">${c.stale ? 'Нет данных' : escapeText(c.status_label)}</span>
    </span>
    <span class="track"><i style="width:${c.stale ? 0 : c.occupancy_pct}%"></i></span>
    <span class="placeFoot">
      <span class="placeNow">${placeNow(c)}</span>
      <span class="forecastLink">Когда людно ${icon('next')}</span>
    </span>
    ${queue ? `<small class="placeFresh">${queue}</small>` : ''}`;
}

// Оставляем кнопки на месте при опросе сервера, чтобы не терять фокус с клавиатуры.
function renderPlaces() {
  if (!state.campus || $('occupancyPanel').inert) return;
  const list = state.places.filter(c => state.campus === c.campus_id);
  const grid = $('places');
  const ids = list.map(c => c.id).join(',');
  if (grid.dataset.ids !== ids) {
    grid.dataset.ids = ids;
    grid.replaceChildren();
    if (!list.length) grid.textContent = 'В этом корпусе пока нет точек питания.';
    for (const place of list) {
      const btn = document.createElement('button');
      btn.onclick = () => showForecast(place.id);
      grid.append(btn);
    }
  }
  const previous = state.focus;
  if (!list.some(c => c.id === state.focus)) state.focus = list[0]?.id;
  grid.inert = false;
  grid.removeAttribute('aria-busy');
  list.forEach((place, i) => {
    const btn = grid.children[i];
    btn.className = 'place ' + (place.stale ? 'stale' : place.status);
    btn.setAttribute('aria-current', state.focus === place.id);
    const markup = placeContent(place);
    if (btn.contentKey !== markup) {
      morph(btn, markup);   // полоса загрузки плавно меняет длину, а не рисуется заново
      btn.contentKey = markup;
    }
  });
  $('forecastSide').hidden = !list.length;
  const selected = list.find(c => c.id === state.focus);
  if (selected) {
    const seats = selected.stale ? 'Нет свежих данных о зале' :
      `Свободно ${selected.free} ${plural(selected.free, 'место', 'места', 'мест')}`;
    $('freeSeats').textContent = [seats, queueLabel(selected)].filter(Boolean).join(' / ');
  }
  if (state.focus && previous !== state.focus && isWide.matches) loadForecast();
}

let refreshVersion = 0;
async function refresh() {
  // Оператору нужны все точки в его отдельной панели.
  const staff = $('operator').open;
  if (!staff && (!state.campus || $('occupancyPanel').inert)) return;
  // Пересчитываем видимый прогноз при смене минуты и после возвращения на вкладку.
  const now = Date.now();
  if ((isWide.matches || $('forecastDialog').open) && Math.floor(now / 60000) !== forecastMinute
      && (state.day === weekday(now) || state.day === forecastToday)) loadForecast();
  const version = ++refreshVersion;
  try {
    const places = await api(staff ? 'canteens' : 'canteens?campus_id=' + encodeURIComponent(state.campus));
    if (version !== refreshVersion) return;
    // Внутри корпуса порядок точек задаёт сервер: Юник 1 и -1 этаж, затем остальные, как в меню заказа.
    state.places = places.sort((a,b) => rank(a.campus_id) - rank(b.campus_id));
    renderPlaces();
    if ($('operator').open) renderStaff();
    $('error').hidden = true;
  } catch (error) {
    if (version !== refreshVersion) return;
    $('error').hidden = false;
    $('error').textContent = 'Не удалось обновить данные. Повторяем подключение…';
  }
}

function showForecast(id) {
  state.focus = id;
  renderPlaces();
  if (!isWide.matches) {
    $('forecastDialog').append($('forecast'));
    $('forecastDialog').showModal();
  }
  loadForecast();
}
$('forecastDialog').onclose = () => $('forecastSide').append($('forecast'));
isWide.onchange = () => {
  if (isWide.matches && state.focus) {
    $('forecastDialog').close();
    $('forecastSide').append($('forecast'));
    loadForecast();
  }
};

let forecastVersion = 0;
let forecastMinute = -1;
let forecastToday;
async function loadForecast() {
  if ($('occupancyPanel').inert) return;
  const point = state.places.find(c => c.id === state.focus);
  if (!point) return;
  const version = ++forecastVersion;
  const requestedAt = Date.now();
  forecastMinute = Math.floor(requestedAt / 60000);
  forecastToday = weekday(requestedAt);
  const body = $('stats');
  // Пока грузится другой день, прежний график остаётся на месте: страница не сжимается и не прыгает.
  if (!body.childElementCount) body.innerHTML = '<p>Загружаем статистику…</p>';
  body.setAttribute('aria-busy', 'true');
  try {
    const data = await api(`canteens/${point.id}/forecast?day_of_week=${state.day}`);
    if (version !== forecastVersion) return;
    $('placeName').innerHTML = placeLabel(point).title;
    $('forecast').classList.remove('switching');
    if (!data.has_enough_data) {
      morph(body, `<p class="empty">${icon('chart')}${escapeText(data.message)}</p>`);
      return;
    }
    const now = Date.now();
    const today = weekday(now) === data.day_of_week;
    const [hour, minute] = clock(now).split(':').map(Number);
    const minuteNow = hour * 60 + minute;
    const fine = data.slot_minutes < 60;
    const bars = data.hours.map(h => {
      const start = h.hour * 60 + h.minute;
      const current = today && minuteNow >= start && minuteNow < start + data.slot_minutes;
      const quiet = h.is_quiet_recommended && (!today || start >= minuteNow);
      const marked = h.is_peak || quiet || !fine;
      return `
      <div class="column ${h.is_peak ? 'peak' : quiet ? 'quiet' : ''}${current ? ' now' : ''}"
          title="${h.label} / ${pct(h.avg_pct)} / замеров ${h.samples}">
        ${marked ? `<span>${Math.round(h.avg_pct)}%</span>` : ''}
        <i style="height:${h.avg_pct * .86}%"></i>${!fine || h.minute === 0 ? `<small>${h.hour}</small>` : ''}
      </div>`;
    }).join('');
    // Столбики остаются теми же элементами и плавно меняют высоту при выборе другого дня.
    morph(body, `
      <div class="chart${fine ? ' fine' : ''}" role="img" aria-label="${escapeText(data.day_name)}. ${data.hours.map(h => h.label + ' - ' + pct(h.avg_pct)).join(', ')}">${bars}</div>
      <p>${data.demo_data ? 'Пример средней загрузки' : 'Средняя загрузка'} ${fine ? `за каждые ${data.slot_minutes} минут` : 'по часам'}.${data.message ? ' ' + escapeText(data.message) : ''}</p>`);
  } catch (error) {
    if (version === forecastVersion) {
      $('forecast').classList.remove('switching');
      body.textContent = error.message;
    }
  } finally {
    if (version === forecastVersion) body.removeAttribute('aria-busy');
  }
}
const selectClockCampus = operatorClock(api);
// Точка питания и скорость часов - тот же список, что у выбора корпуса и времени выдачи: ровная рамка,
// подсветка только под курсором и при открытом списке.
orderSelect($('point'));
orderSelect($('orderSpeed'));
function openStaff() {
  $('accountDialog').close();
  $('staffMessage').hidden = true;
  renderStaff(state.focus);
  $('operator').showModal();
  refresh();
}
function renderStaff(selected = Number($('point').value)) {
  const select = $('point');
  const ids = state.places.map(c => c.id).join(',');
  if (select.dataset.ids !== ids) {
    select.dataset.ids = ids;
    select.replaceChildren(...state.places.map(c => {
      const { name, floor } = splitPlace(c.name);
      return new Option(c.campus_code + ' / ' + name + (floor ? ' (' + floor + ' этаж)' : ''), c.id);
    }));
  }
  if (state.places.some(c => c.id === selected)) select.value = String(selected);
  const c = state.places.find(c => c.id === Number(select.value));
  const campus = state.campuses.find(item => item.id === c?.campus_id && item.order_enabled);
  selectClockCampus(state.operatorClock ? campus : null);
  if (!c) return;
  const counting = c.streams || [];
  const hall = [`Зал: занято ${c.occupied} из ${c.capacity}`, sourceName(c.source, counting.includes('hall')),
    c.stale ? 'данные устарели' : ago(c.age_sec)];
  const queue = c.queue === null || c.queue === undefined ? 'Очередь: нет свежих данных'
    : `Очередь: ${c.queue} ${plural(c.queue, 'человек', 'человека', 'человек')} / ${ago(c.queue_age_sec)}`;
  $('current').textContent = hall.filter(Boolean).join(' / ') + '. ' + queue + '.';
  const problem = c.stream_message;
  $('streamState').textContent = problem || '';
  $('streamState').hidden = !problem;
  $('occupied').placeholder = c.occupied;
  $('occupied').max = c.capacity;   // больше мест, чем в зале, занять нельзя: браузер подскажет сразу
  $('queueLen').placeholder = c.queue ?? 0;
  $('capacity').placeholder = c.capacity;
  $('stopStream').hidden = !c.stream_active;
  $('simulate').disabled = c.stream_active;
}
state.target = 'hall';
for (const button of $('countTarget').querySelectorAll('button')) {
  button.onclick = () => {
    state.target = button.dataset.target;
    for (const other of $('countTarget').querySelectorAll('button'))
      other.setAttribute('aria-pressed', other === button);
  };
}
$('deviceCamera').onclick = async () => {
  const id = Number($('point').value);
  const place = state.places.find(c => c.id === id);
  if (!place) return;
  $('deviceCamera').disabled = true;
  try {
    const { openCameraTest } = await import('./camera-test.js?v=5');
    openCameraTest({
      canteenId: id, name: foodText(place.name), target: state.target,
      onClose: () => { refresh(); },
    });
  } catch (error) {
    report('Не удалось открыть камеру. Обновите страницу.', true);
    console.error(error);
  } finally {
    $('deviceCamera').disabled = false;
  }
};
$('point').onchange = () => {
  $('staffMessage').hidden = true;
  for (const form of $('operator').querySelectorAll('form:not(#clockForm)')) form.reset();
  renderStaff();
};
function report(text, error = false) {
  $('staffMessage').textContent = text;
  $('staffMessage').classList.toggle('error', error);
  $('staffMessage').hidden = false;
}
async function update(action, payload, message, method = 'POST') {
  const id = Number($('point').value);
  if (!id) return;
  const inputs = $('operator').querySelectorAll('button:not(.close, #clockForm button), select:not(#clockForm select), input:not(#clockForm input)');
  inputs.forEach(item => item.disabled = true);
  // Поля заблокированы на время запроса, но не бледнеют: окно не мигает при каждом «Записать».
  $('operator').classList.add('busy');
  report('Обрабатываем запрос…');
  try {
    const result = await api(`canteens/${id}/${action}`, method, payload);
    report(typeof message === 'function' ? message(result) : message);
    await refresh();
    if (isWide.matches && id === state.focus) loadForecast();
  } catch (error) {
    report(error.message, true);
    if (state.user?.role !== 'staff') {
      $('operator').close();
      accountUI.open();
    }
  } finally {
    inputs.forEach(item => item.disabled = false);
    $('operator').classList.remove('busy');
    renderStaff();
  }
}
$('simulate').onclick = () => update('stream/start', {mode:'simulator'}, 'Симулятор запущен.');
$('stopStream').onclick = () => update('stream/stop', null, 'Поток остановлен.');
$('stream').onsubmit = event => {
  event.preventDefault();
  const target = state.target;
  update('stream/start', {mode:'camera', camera_source:$('cameraSrc').value, target},
    r => `Камера подключена: ${target === 'queue' ? 'считает очередь' : 'считает зал'}. Первое число появится через пару секунд.`);
};
const counted = r => r.target === 'queue'
  ? `В очереди - ${r.queue ?? r.raw_detected_people}.`
  : `Занято ${r.clamped_occupied} из ${r.capacity}. Свободно ${r.free}.`;
$('upload').onsubmit = event => {
  event.preventDefault();
  const file = $('media').files[0];
  if (!file) return;
  if (file.size > 25 * 1024 * 1024) return report('Выберите файл до 25 МБ.', true);
  const data = new FormData();
  data.append('file', file);
  update('count/media?target=' + state.target, data, r =>
    `Обработано кадров - ${r.frames_processed}. Людей в кадре - ${r.raw_detected_people}. ${counted(r)}`);
};
$('manual').onsubmit = event => {
  event.preventDefault();
  update('count/manual', {detected_people:$('occupied').valueAsNumber, source:'manual_test'}, counted);
};
$('queueForm').onsubmit = event => {
  event.preventDefault();
  update('count/manual', {detected_people:$('queueLen').valueAsNumber, source:'manual_test', target:'queue'}, counted);
};
$('seats').onsubmit = event => {
  event.preventDefault();
  update('capacity', {capacity:$('capacity').valueAsNumber}, r => `Вместимость изменена. Всего мест - ${r.capacity}.`, 'PATCH');
};

async function initFood() {
  initFoodPaging();
  window.addEventListener('hashchange', showFoodSection);
  segments($('days'), days.map((d,i) => [i,d]), state.day, day => {
    state.day = day;
    loadForecast();
  });
  async function loadCampuses() {
    try {
      const campuses = await api('campuses');
      if (state.user) {
        const saved = await api('preferences/campus');
        state.savedCampus = saved.campus;
      } else {
        try { state.savedCampus = localStorage.getItem(campusKey); } catch { /* Первый вход. */ }
      }
      if (!state.savedCampus && (state.user || location.hash === '#order')) {
        const first = campuses.find(c => c.order_enabled);
        if (first) saveCampus(first.id);
      }
      if (!campuses.length) throw new Error('Нет доступных корпусов');
      state.campuses = campuses.map(campus => ({
        ...campus,
        label: campus.address.replace(/^(пр-т|ул\.)\s+/i, '').replace(/,\s*д\.\s*/i, ' '),
      })).sort((a,b) => a.label.localeCompare(b.label, 'ru', { numeric: true }));
      renderCampusMenu();
      $('error').hidden = true;
      restoreCampus();
    } catch {
      $('error').hidden = false;
      $('error').textContent = 'Не удалось загрузить список корпусов. Повторяем подключение…';
      setTimeout(loadCampuses, 5000);
    }
  }
  const cameraButton = $('cameraTest');
  const cameraError = $('cameraLoadError') || $('error');
  $('reloadCamera')?.addEventListener('click', () => location.reload());
  cameraButton.onclick = async () => {
    cameraButton.disabled = true;
    cameraError.hidden = true;
    try {
      const { openCameraTest } = await import('./camera-test.js?v=5');
      openCameraTest();
    } catch (error) {
      if (cameraError.id === 'error') cameraError.textContent = 'Не удалось загрузить тест камеры. Обновите страницу.';
      cameraError.hidden = false;
      console.error('Ошибка загрузки теста камеры', error);
    } finally {
      cameraButton.disabled = false;
    }
  };
  let cameraRetry;
  async function connectCamera() {
    clearTimeout(cameraRetry);
    try {
      const health = await api('health');
      applySession(health);
      state.testTools = health.test_tools_enabled === true;
      state.operatorClock = health.operator_clock_enabled === true;
      $('simulate').hidden = !state.testTools;
      // Без OpenCV сервер не читает видео и камеры: не предлагаем то, что не сработает.
      $('serverCamera').hidden = health.video_enabled === false;
      $('media').accept = health.video_enabled === false ? '.jpg,.jpeg,.png,.webp' : '.jpg,.jpeg,.png,.webp,.mp4,.avi,.mov,.mkv';
      if (currentlyOrdering()) {
        $('error').hidden = true;
        prepareOrder();
      }
      cameraButton.hidden = !health.camera_test_enabled;
      if (cameraButton.hidden) cameraError.hidden = true;
      if (!state.campuses.length) await loadCampuses();
    } catch {
      if (location.hash === '#order' && !state.account) {
        $('error').textContent = 'Не удалось загрузить профиль. Повторяем подключение…';
        $('error').hidden = false;
      }
      cameraRetry = setTimeout(connectCamera, 5000);
    }
  }
  await connectCamera();
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      connectCamera();
      refresh();
    }
  });
}

// Плитка «Питание» на странице сервисов показывает активный заказ, как в исходной версии.
const badgeStates = {
  awaiting_payment: 'Ждёт оплаты', paid: 'Принят', awaiting_decision: 'Нужен ответ',
  cooking: 'Готовится', ready: 'Готов к выдаче',
};
async function showFoodBadge() {
  const tile = document.querySelector('.foodTile');
  try {
    if (document.hidden) return;
    const [health, campuses] = await Promise.all([api('health'), api('campuses')]);
    applySession(health);
    if (!state.account || state.user?.role === 'staff') return;
    const active = [];
    for (const campus of campuses.filter(c => c.order_enabled)) {
      const response = await fetch(`/api/preorder/${encodeURIComponent(campus.id)}/api/v1/orders`, { cache: 'no-store', headers: { 'X-Expected-Account': state.account } });
      if (response.ok) active.push(...(await response.json()).orders.filter(o => o.active && badgeStates[o.status]));
    }
    let badge = tile.querySelector('.foodBadge');
    if (!active.length) return badge?.remove();
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'foodBadge';
      tile.append(badge);
    }
    const [first] = active;
    badge.classList.toggle('ready', active.some(o => o.status === 'ready'));
    badge.classList.toggle('ask', active.some(o => o.status === 'awaiting_decision'));
    badge.textContent = active.length > 1 ? 'Активных заказов: ' + active.length : `№ ${first.number} / ${badgeStates[first.status]}`;
    tile.href = '/services/food#order';
  } catch { /* Без бейджа плитка работает как обычно. */ }
  finally { setTimeout(showFoodBadge, 15000); }
}

if (isFood) initFood();
else showFoodBadge();
