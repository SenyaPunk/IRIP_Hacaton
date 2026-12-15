import { foodAccess } from './food-access.js';
import { foodText, splitPlace } from './food-labels.js';
import { serverClock, weekday } from './moscow-time.js';
import { operatorClock } from './operator-clock.js';

const $ = id => document.getElementById(id);
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
const escapeText = text => String(text).replace(/[&<>]/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;'}[c]));
const pct = n => n.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + '%';
const tokenKey = 'pulse_food_token';
const campusKey = 'pulse_food_campus';
const isFood = location.pathname === '/services/food';
const isWide = matchMedia('(min-width: 992px)');
const days = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
const clock = serverClock();
const state = {
  token: localStorage.getItem(tokenKey), user: null, places: [], campuses: [], campus: null,
  testTools: false, account: null, openHistory: false,
  focus: null, day: weekday(clock.now()), followToday: true,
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

async function api(path, method = 'GET', body, token = localStorage.getItem(tokenKey)) {
  const headers = {};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body && !(body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, { method, headers, body });
  const result = await response.json();
  if (!response.ok) {
    if (response.status === 401 && method !== 'GET' && path !== 'auth/login' && token === state.token) setSession(null);
    const msg = typeof result.detail === 'string' ? result.detail : 'Проверьте введённые данные.';
    throw new Error(msg);
  }
  return result;
}

function setSession(session) {
  state.token = session?.token;
  state.user = session?.user;
  if (state.token) localStorage.setItem(tokenKey, state.token);
  else localStorage.removeItem(tokenKey);
  const staff = state.user?.role === 'staff';
  if (currentlyOrdering()) prepareOrder();
  $('roleLabel').textContent = staff ? 'Оператор' : 'Студент';
  $('openStaff').hidden = !staff || !isFood;
  $('logout').hidden = !state.token;
  $('manage').hidden = !staff;
  $('staffEntry').hidden = staff;
  $('login').hidden = staff;
  $('accountTitle').textContent = staff ? 'Оператор' : 'Вход для сотрудников';
}

function profile() {
  $('accountError').hidden = true;
  $('accountDialog').showModal();
  if (!$('login').hidden) $('login').elements.password.focus();
}
$('profile').onclick = profile;
$('staffEntry').onclick = profile;
$('manage').onclick = openStaff;
$('openStaff').onclick = openStaff;

async function logout() {
  if (state.token) await api('auth/logout', 'POST').catch(() => {});
  setSession(null);
}
$('logout').onclick = async () => {
  await logout();
  $('accountDialog').close();
};

$('accountDialog').addEventListener('close', () => {
  $('login').reset();
});
$('login').onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('button');
  submit.disabled = true;
  $('accountError').hidden = true;
  try {
    const session = await api('auth/login', 'POST', Object.fromEntries(new FormData(form)));
    if (!$('accountDialog').open || session.user.role !== 'staff') {
      await api('auth/logout', 'POST', undefined, session.token).catch(() => {});
      if (!$('accountDialog').open) return;
      throw new Error('Для входа нужна учётная запись сотрудника.');
    }
    setSession(session);
    $('accountDialog').close();
    if (isFood && !currentlyOrdering()) openStaff();
  } catch (error) {
    $('accountError').textContent = error.message;
    $('accountError').hidden = false;
    form.elements.password.select();
  } finally { submit.disabled = false; }
};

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
      localStorage.setItem(campusKey, campus.id);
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
    state.campus = campus.id;
    state.focus = null;
    ++forecastVersion;
    $('forecastDialog').close();
    $('forecastSide').hidden = true;
    $('places').removeAttribute('data-ids');
    $('places').textContent = 'Загружаем точки питания…';
  }
  showFoodSection();
}

function restoreCampus() {
  // По ссылке с плитки или уведомления покажем заказы, сохранив обычный выбор корпуса.
  const url = new URL(location.href);
  if (url.hash === '#order' && url.searchParams.has('orders')) {
    const requested = url.searchParams.get('orders');
    const target = state.campuses.find(c => c.order_enabled && c.id === requested)
      || state.campuses.find(c => c.order_enabled && c.id === localStorage.getItem(campusKey))
      || state.campuses.find(c => c.order_enabled);
    url.searchParams.delete('orders');
    history.replaceState(history.state, '', url);
    if (target) {
      state.openHistory = true;
      return selectCampus(target);
    }
  }
  const saved = localStorage.getItem(campusKey);
  const campus = state.campuses.find(c => c.id === saved);
  if (saved && !campus) localStorage.removeItem(campusKey);
  selectCampus(campus);
}

function currentlyOrdering() {
  return state.campus && location.hash === '#order';
}

function showFoodSection() {
  if (!state.campus) return;
  const campus = state.campuses.find(item => item.id === state.campus);
  const { enabled, ordering, redirect } = foodAccess(campus, location.hash);
  $('foodSections').hidden = $('orderPanel').hidden = !enabled;
  if (redirect) history.replaceState(history.state, '', '#occupancy');
  $('occupancyTab').setAttribute('aria-current', ordering ? 'false' : 'location');
  $('orderTab').setAttribute('aria-current', ordering ? 'location' : 'false');
  $('occupancyPanel').inert = ordering;
  $('orderPanel').inert = !ordering;
  if (!ordering) {
    state.openHistory = false;
    releaseOrder();
    if (!enabled) $('orderPanel').replaceChildren();
    refresh();
    if (isWide.matches && state.focus) loadForecast();
    return;
  }

  ++refreshVersion;
  $('error').hidden = true;
  $('forecastDialog').close();
  prepareOrder();
}

let orderKey, disposeOrder;
function releaseOrder() {
  orderKey = null;
  disposeOrder?.();
  disposeOrder = null;
}

async function prepareOrder() {
  const campus = state.campuses.find(item => item.id === state.campus);
  if (!foodAccess(campus, location.hash).enabled) return;
  const staff = state.user?.role === 'staff';
  const key = [campus.id, staff, state.testTools, state.account, state.token].join(':');
  if (orderKey === key) return;
  releaseOrder();
  orderKey = key;
  const host = document.createElement('div');
  $('orderPanel').replaceChildren(host);
  host.innerHTML = '<p class="hint block">Загружаем заказы…</p>';
  // Не читаем корзину и сохранённые коды до подтверждения текущей сессии.
  if (!staff && !state.account) return;
  try {
    const { renderOrder } = await import('./food-order.js?v=9');
    if (key === orderKey && host.isConnected) {
      disposeOrder = renderOrder(host, { campus, staff, escapeText, token: state.token,
        testTools: state.testTools, account: state.account, openHistory: state.openHistory });
      state.openHistory = false;
    }
  } catch (error) {
    if (key !== orderKey || !host.isConnected) return;
    console.error(error);
    orderKey = null;
    host.innerHTML = '<p class="notice">Не удалось загрузить заказы. <button class="link">Повторить</button></p>';
    host.querySelector('button').onclick = prepareOrder;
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
    if (gesture?.page === 0 && location.hash !== '#order') releaseOrder();
    gesture = null;
    content.classList.remove('swiping');
    content.style.removeProperty('--position');
  }
  content.addEventListener('pointerdown', event => {
    reset();
    suppressClick = false;
    if (tabs.hidden) return;
    if (!event.isPrimary || event.button !== 0 || event.target.closest('input, textarea, select, .order-options, .order-select, dialog, [contenteditable]')) return;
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
    if (tabs.hidden) return;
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

function sourceName(c) {
  if (c.stream_active) return c.source === 'live_simulator' ? 'Симулятор' : 'Камера';
  if (c.source === 'manual_test') return 'Ручной ввод';
  if (c.source.startsWith('media_')) return 'Фото или видео';
  if (c.source.startsWith('live_')) return 'Поток остановлен';
  return '';
}

// Название в базе связывает зал с предзаказом. Этаж выделяем только при показе.
function placeLabel({ name, location_hint: hint }) {
  const { name: place, floor } = splitPlace(name);
  hint = foodText(hint);
  if (!floor) return { title: escapeText(place), hint };
  const title = `${escapeText(place)} <span class="placeFloor">(${floor} этаж)</span>`;
  hint = hint.replace(`Холл ${floor} этажа, `, 'Холл ').replace(`Этаж ${floor}, `, '');
  return { title, hint: hint.charAt(0).toUpperCase() + hint.slice(1) };
}

function placeContent(c) {
  const { title, hint } = placeLabel(c);
  return `
    <span class="placeHead">
      <span class="placeText">
        <strong>${title}</strong>
        <small>${escapeText(hint)}</small>
      </span>
      <span class="badge">${escapeText(c.status_label)}</span>
    </span>
    <span class="track"><i style="width:${c.occupancy_pct}%"></i></span>
    <span class="placeFoot">
      <span>Занято ${c.occupied} из ${c.capacity} / ${pct(c.occupancy_pct)}</span>
      <span class="forecastLink">Когда людно ${icon('next')}</span>
    </span>`;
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
  list.forEach((place, i) => {
    const btn = grid.children[i];
    btn.className = 'place ' + place.status;
    btn.setAttribute('aria-current', state.focus === place.id);
    const markup = placeContent(place);
    if (btn.contentKey !== markup) {
      btn.innerHTML = markup;
      btn.contentKey = markup;
    }
  });
  $('forecastSide').hidden = !list.length;
  const selected = list.find(c => c.id === state.focus);
  if (selected) $('freeSeats').textContent = 'Свободных мест сейчас - ' + selected.free;
  if (state.focus && previous !== state.focus && isWide.matches) loadForecast();
}

let refreshVersion = 0;
async function refresh() {
  updateForecastDay();
  // Оператору нужны все точки в его отдельной панели.
  const staff = $('operator').open;
  if (!staff && (!state.campus || $('occupancyPanel').inert)) return;
  const version = ++refreshVersion;
  try {
    const places = await api(staff ? 'canteens' : 'canteens?campus_id=' + encodeURIComponent(state.campus));
    if (version !== refreshVersion) return;
    // Внутри корпуса порядок точек выдачи задаёт сервер, включая этажи «Юника».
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
async function loadForecast() {
  if ($('occupancyPanel').inert) return;
  const point = state.places.find(c => c.id === state.focus);
  if (!point) return;
  const version = ++forecastVersion;
  $('placeName').innerHTML = placeLabel(point).title;
  const body = $('stats');
  body.innerHTML = '<p>Загружаем статистику…</p>';
  try {
    const data = await api(`canteens/${point.id}/forecast?day_of_week=${state.day}`);
    if (version !== forecastVersion) return;
    if (!data.has_enough_data) {
      body.innerHTML = `<p class="empty">${icon('chart')}${escapeText(data.message)}</p>`;
      return;
    }
    const bars = data.hours.map(h => `
      <div class="column ${h.is_peak ? 'peak' : h.is_quiet_recommended ? 'quiet' : ''}"
          title="${h.label} / ${pct(h.avg_pct)} / замеров ${h.samples}">
        <span>${Math.round(h.avg_pct)}%</span>
        <i style="height:${h.avg_pct * .86}%"></i><small>${h.hour}</small>
      </div>`).join('');
    body.innerHTML = `
      <div class="chart" role="img" aria-label="${escapeText(data.day_name)}. ${data.hours.map(h => h.label + ' - ' + pct(h.avg_pct)).join(', ')}">${bars}</div>
      <p>Средняя загрузка по часам.</p>`;
  } catch (error) {
    if (version === forecastVersion) body.textContent = error.message;
  }
}
const selectClockCampus = operatorClock(api);

function openStaff() {
  $('accountDialog').close();
  $('staffMessage').hidden = true;
  $('operator').showModal();
  renderStaff(state.focus);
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
  $('current').textContent = [`Занято ${c.occupied} из ${c.capacity}`, sourceName(c)].filter(Boolean).join(' / ');
  $('occupied').placeholder = c.occupied;
  $('capacity').placeholder = c.capacity;
  $('stopStream').hidden = !c.stream_active;
  $('simulate').disabled = c.stream_active;
}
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
  const inputs = $('operator').querySelectorAll('button:not(.close, #clockForm button), select, input:not(#orderTime)');
  inputs.forEach(item => item.disabled = true);
  report('Обрабатываем запрос…');
  try {
    const result = await api(`canteens/${id}/${action}`, method, payload);
    report(typeof message === 'function' ? message(result) : message);
    await refresh();
    if (isWide.matches && id === state.focus) loadForecast();
  } catch (error) {
    report(error.message, true);
    if (!state.token) {
      $('operator').close();
      profile();
    }
  } finally {
    inputs.forEach(item => item.disabled = false);
    renderStaff();
  }
}
$('simulate').onclick = () => update('stream/start', {mode:'simulator'}, 'Симулятор запущен.');
$('stopStream').onclick = () => update('stream/stop', null, 'Поток остановлен.');
$('stream').onsubmit = event => {
  event.preventDefault();
  update('stream/start', {mode:'camera', camera_source:$('cameraSrc').value}, 'Камера подключена.');
};
$('upload').onsubmit = event => {
  event.preventDefault();
  const file = $('media').files[0];
  if (!file) return;
  if (file.size > 25 * 1024 * 1024) return report('Выберите файл до 25 МБ.', true);
  const data = new FormData();
  data.append('file', file);
  update('count/media', data, r => `Обработано кадров - ${r.frames_processed}. Людей - ${r.raw_detected_people}. Занято ${r.clamped_occupied} из ${r.capacity}.`);
};
$('manual').onsubmit = event => {
  event.preventDefault();
  update('count/manual', {detected_people:$('occupied').valueAsNumber, source:'manual_test'},
    r => `Занято ${r.clamped_occupied} из ${r.capacity}. Свободно ${r.free}.`);
};
$('seats').onsubmit = event => {
  event.preventDefault();
  update('capacity', {capacity:$('capacity').valueAsNumber}, r => `Вместимость изменена. Всего мест - ${r.capacity}.`, 'PATCH');
};

function renderDays() {
  segments($('days'), days.map((d,i) => [i,d]), state.day, day => {
    state.day = day;
    state.followToday = day === weekday(clock.now());
    loadForecast();
  });
}

function updateForecastDay() {
  const today = weekday(clock.now());
  if (!state.followToday || state.day === today) return;
  state.day = today;
  renderDays();
  if (isWide.matches || $('forecastDialog').open) loadForecast();
}

async function initFood() {
  initFoodPaging();
  window.addEventListener('hashchange', showFoodSection);
  renderDays();
  async function loadCampuses() {
    try {
      const campuses = await api('campuses');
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
      const { openCameraTest } = await import('./camera-test.js?v=3');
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
      clock.sync(health);
      updateForecastDay();
      state.account = health.order_guest;
      state.testTools = health.test_tools_enabled === true;
      state.operatorClock = health.operator_clock_enabled === true;
      $('simulate').hidden = !state.testTools;
      if (currentlyOrdering()) {
        $('error').hidden = true;
        prepareOrder();
      }
      cameraButton.hidden = !health.camera_test_enabled;
      if (cameraButton.hidden) cameraError.hidden = true;
    } catch {
      if (location.hash === '#order' && !state.account) {
        $('error').textContent = 'Не удалось загрузить профиль. Повторяем подключение…';
        $('error').hidden = false;
      }
      cameraRetry = setTimeout(connectCamera, 5000);
    }
  }
  connectCamera();
  await loadCampuses();
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      connectCamera();
      refresh();
    }
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && state.campuses.length) restoreCampus();
  });
}

async function restoreSession() {
  const token = localStorage.getItem(tokenKey);
  const user = token ? await api('auth/me').catch(() => null) : null;
  if (localStorage.getItem(tokenKey) === token) setSession(user ? { token, user } : null);
}
restoreSession();
window.addEventListener('pageshow', event => { if (event.persisted) restoreSession(); });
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
    if (!health.order_guest) return;
    const active = [];
    for (const campus of campuses.filter(c => c.order_enabled)) {
      // Студента определяет cookie гостя, как и в разделе заказа.
      const response = await fetch(`/api/preorder/${encodeURIComponent(campus.id)}/api/v1/orders`, { cache: 'no-store' });
      if (response.ok) {
        const { orders } = await response.json();
        for (const o of orders) {
          if (o.active && badgeStates[o.status]) active.push({ ...o, campus: campus.id });
        }
      }
    }
    let badge = tile.querySelector('.foodBadge');
    if (!active.length) {
      tile.href = '/services/food';
      badge?.remove();
      return;
    }
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'foodBadge';
      tile.append(badge);
    }
    const [first] = active;
    badge.classList.toggle('ready', active.some(o => o.status === 'ready'));
    badge.classList.toggle('ask', active.some(o => o.status === 'awaiting_decision'));
    badge.textContent = active.length > 1 ? 'Активных заказов: ' + active.length : `№ ${first.number} / ${badgeStates[first.status]}`;
    tile.href = '/services/food?orders=' + encodeURIComponent(first.campus) + '#order';
  } catch { /* Без бейджа плитка работает как обычно. */ }
  finally { setTimeout(showFoodBadge, 15000); }
}

if (isFood) initFood();
else showFoodBadge();
