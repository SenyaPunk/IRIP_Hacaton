const $ = id => document.getElementById(id);
const icon = name => `<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
const escapeText = text => String(text).replace(/[&<>]/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;'}[c]));
const pct = n => n.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + '%';
const tokenKey = 'pulse_food_token';
const isFood = location.pathname === '/services/food';
const isWide = matchMedia('(min-width: 992px)');
const days = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];
const state = {
  token: localStorage.getItem(tokenKey), user: null, places: [], campus: '',
  focus: null, day: Math.min(5, (new Date().getDay() + 6) % 7),
};

$('services').hidden = isFood;
$('food').hidden = $('foodCrumb').hidden = !isFood;
if (isFood) document.title = 'Питание · Пульс РТУ МИРЭА';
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
  const token = localStorage.getItem(tokenKey);
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body && !(body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, { method, headers, body });
  const result = await response.json();
  if (!response.ok) {
    if (response.status === 401 && method !== 'GET' && path !== 'auth/login') setSession(null);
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
  $('roleLabel').textContent = staff ? 'Оператор' : 'Студент';
  $('openStaff').hidden = !staff || !isFood;
  $('logout').hidden = !state.token;
  $('manage').setAttribute('aria-label', staff ? 'Панель оператора' : 'Настройки сервиса');
  $('manage').querySelector('use').setAttribute('href', '/static/icons.svg#' + (staff ? 'settings' : 'more'));
  for (const role of document.querySelectorAll('[data-role]'))
    role.setAttribute('aria-pressed', role.dataset.role === (state.user?.role || 'student'));
}

function profile() {
  $('accountError').hidden = true;
  $('accountDialog').showModal();
}
$('profile').onclick = profile;
$('manage').onclick = () => state.user?.role === 'staff' ? openStaff() : profile();
$('openStaff').onclick = openStaff;

async function logout() {
  if (state.token) await api('auth/logout', 'POST').catch(() => {});
  setSession(null);
}
$('logout').onclick = async () => {
  await logout();
  $('accountDialog').close();
};

// Демо-аккаунты принадлежат только локальному прототипу.
for (const role of document.querySelectorAll('[data-role]')) {
  role.onclick = async () => {
    const username = role.dataset.role;
    const roles = document.querySelectorAll('[data-role]');
    roles.forEach(r => r.disabled = true);
    try {
      if (state.user?.role !== username) {
        await logout();
        const password = username === 'staff' ? 'staff123' : 'student123';
        setSession(await api('auth/login', 'POST', {username, password}));
      }
      if (!$('accountDialog').open) return;
      $('accountDialog').close();
      if (username === 'staff' && isFood) openStaff();
    } catch (error) {
      $('accountError').textContent = error.message;
      $('accountError').hidden = false;
    } finally { roles.forEach(r => r.disabled = false); }
  };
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
function renderCampusFilter(campuses) {
  const options = campuses.sort((a,b) => rank(a.id) - rank(b.id)).map(c => [c.id, c.code]);
  segments($('campus'), [['','Все корпуса'], ...options], state.campus, id => {
    state.campus = id;
    renderPlaces();
  });
}

function sourceName(c) {
  if (c.stream_active) return c.source === 'live_simulator' ? 'Симулятор' : 'Камера';
  if (c.source === 'manual_test') return 'Ручной ввод';
  if (c.source.startsWith('media_')) return 'Фото или видео';
  if (c.source.startsWith('live_')) return 'Поток остановлен';
  return 'Демо';
}

function placeContent(c) {
  const kind = /кофе/i.test(c.name) ? 'cup' : /буфет/i.test(c.name) ? 'bread' : 'food';
  return `
    <span class="placeHead">
      <span class="kind ${kind}">${icon(kind)}</span>
      <span class="placeText">
        <strong>${escapeText(c.name)}</strong>
        <small>${escapeText(c.campus_code)} · ${escapeText(c.location_hint)}</small>
      </span>
      <span class="badge">${escapeText(c.status_label)}</span>
    </span>
    <span>
      <span class="metrics">
        <span><b>${c.free}</b> свободно</span>
        <span>Занято ${c.occupied} из ${c.capacity} · ${pct(c.occupancy_pct)}</span>
      </span>
      <span class="track"><i style="width:${c.occupancy_pct}%"></i></span>
    </span>
    <span class="placeFoot">
      <span class="source">${sourceName(c)} · ${escapeText(c.updated_at.slice(11,16))}</span>
      <span class="forecastLink">${icon('chart')} Когда людно ${icon('next')}</span>
    </span>`;
}

// Оставляем кнопки на месте при опросе сервера, чтобы не терять фокус с клавиатуры.
function renderPlaces() {
  const list = state.places.filter(c => !state.campus || state.campus === c.campus_id);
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
  if (state.focus && previous !== state.focus && isWide.matches) loadForecast();
}

let refreshVersion = 0;
async function refresh() {
  const version = ++refreshVersion;
  try {
    const places = await api('canteens');
    if (version !== refreshVersion) return;
    state.places = places.sort((a,b) => rank(a.campus_id) - rank(b.campus_id) || a.id-b.id);
    renderPlaces();
    if ($('operator').open) renderStaff();
    const time = new Date().toLocaleTimeString('ru-RU');
    $('sync').textContent = 'Обновлено в ' + time;
    $('sync').className = 'sync ok';
    $('error').hidden = true;
  } catch (error) {
    if (version !== refreshVersion) return;
    $('sync').textContent = 'Нет связи';
    $('sync').className = 'sync offline';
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
  const point = state.places.find(c => c.id === state.focus);
  if (!point) return;
  const version = ++forecastVersion;
  $('placeName').textContent = point.name + ' · ' + point.campus_code;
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
          title="${h.label} · ${pct(h.avg_pct)} · замеров ${h.samples}">
        <span>${Math.round(h.avg_pct)}%</span>
        <i style="height:${h.avg_pct * .86}%"></i><small>${h.hour}</small>
      </div>`).join('');
    body.innerHTML = `
      <div class="chart" role="img" aria-label="${escapeText(data.day_name)}. ${data.hours.map(h => h.label + ' — ' + pct(h.avg_pct)).join(', ')}">${bars}</div>
      <div class="highlights">
        <div><span>Пик нагрузки</span><b class="peak">${data.peak_label}<em>${pct(data.peak_pct)}</em></b></div>
        <div><span>Тихое время</span><b class="quiet">${data.quiet_label}<em>${pct(data.quiet_pct)}</em></b></div>
      </div>
      <p>Средняя загрузка по часам. Количество замеров за выбранный день недели — ${data.total_samples}.</p>`;
  } catch (error) {
    if (version === forecastVersion) body.textContent = error.message;
  }
}
function openStaff() {
  $('accountDialog').close();
  $('staffMessage').hidden = true;
  renderStaff(state.focus);
  $('operator').showModal();
}
function renderStaff(selected = Number($('point').value)) {
  const select = $('point');
  const ids = state.places.map(c => c.id).join(',');
  if (select.dataset.ids !== ids) {
    select.dataset.ids = ids;
    select.replaceChildren(...state.places.map(c => new Option(c.campus_code + ' · ' + c.name, c.id)));
  }
  if (state.places.some(c => c.id === selected)) select.value = String(selected);
  const c = state.places.find(c => c.id === Number(select.value));
  if (!c) return;
  $('current').textContent = `Занято ${c.occupied} из ${c.capacity} · ${sourceName(c)}`;
  $('occupied').placeholder = c.occupied;
  $('capacity').placeholder = c.capacity;
  $('stopStream').disabled = !c.stream_active;
  $('simulate').disabled = c.stream_active;
}
$('point').onchange = () => {
  $('staffMessage').hidden = true;
  for (const form of $('operator').querySelectorAll('form')) form.reset();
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
  const inputs = $('operator').querySelectorAll('button:not(.close), select, input');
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
  update('count/media', data, r => `Обработано кадров — ${r.frames_processed}. Людей — ${r.raw_detected_people}. Занято ${r.clamped_occupied} из ${r.capacity}.`);
};
$('manual').onsubmit = event => {
  event.preventDefault();
  update('count/manual', {detected_people:$('occupied').valueAsNumber, source:'manual_test'},
    r => `Занято ${r.clamped_occupied} из ${r.capacity}. Свободно ${r.free}.`);
};
$('seats').onsubmit = event => {
  event.preventDefault();
  update('capacity', {capacity:$('capacity').valueAsNumber}, r => `Вместимость изменена. Всего мест — ${r.capacity}.`, 'PATCH');
};

async function initFood() {
  segments($('days'), days.map((d,i) => [i,d]), state.day, day => {
    state.day = day;
    loadForecast();
  });
  async function connect() {
    try {
      const campuses = await api('campuses');
      renderCampusFilter(campuses);
      const health = await api('health');
      if (health.camera_test_enabled) {
        const {openCameraTest} = await import('./camera-test.js');
        $('cameraTest').onclick = openCameraTest;
        $('cameraTest').hidden = false;
      }
    } catch {
      setTimeout(connect, 5000);
    }
  }
  connect();
  await refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
}

async function restoreSession() {
  const token = localStorage.getItem(tokenKey);
  const user = token ? await api('auth/me').catch(() => null) : null;
  if (localStorage.getItem(tokenKey) === token) setSession(user ? { token, user } : null);
}
restoreSession();
window.addEventListener('pageshow', event => { if (event.persisted) restoreSession(); });
if (isFood) initFood();
