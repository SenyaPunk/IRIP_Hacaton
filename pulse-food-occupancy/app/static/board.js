// Табло выдачи «Готовится | Готово к выдаче». Открывается отдельным окном без входа: в данных только
// номера заказов. Обновляется по потоку событий, а при обрыве - каждые 10 секунд.
import { beep, startShift } from './staff-shift.js';
import { serverClock, time } from './moscow-time.js';
import { pickupPlace } from './food-labels.js';

const $ = id => document.getElementById(id);
const [, , campus = 'v78', cafe = ''] = location.pathname.split('/').map(decodeURIComponent);
const base = '/api/preorder/' + encodeURIComponent(campus) + '/api/v1/board/' + encodeURIComponent(cafe);
const clock = serverClock();
let shown = null;                     // номера в «Готово» при прошлой отрисовке: новые подсвечиваем
let source = null, fallback = null, started = false;

function tick() {
  $('bdClock').textContent = time(clock.now());
}

function item(order, fresh) {
  const li = document.createElement('li');
  li.textContent = order.number;
  if (order.label) {
    const small = document.createElement('small');
    small.textContent = order.label;
    li.append(small);
  }
  if (fresh) li.classList.add('bd-new');
  return li;
}

function list(element, orders, text, fresh = new Set()) {
  if (!orders.length) {
    const li = document.createElement('li');
    li.className = 'bd-empty';
    li.textContent = text;
    element.replaceChildren(li);
    return;
  }
  element.replaceChildren(...orders.map(o => item(o, fresh.has(o.number))));
}

function render(data) {
  clock.sync(data);
  const place = pickupPlace(data, campus);
  $('bdTitle').textContent = place.name;
  $('bdWhere').textContent = place.detail;
  $('bdFoot').textContent = 'Покажите QR-код или назовите номер заказа и код из 6 цифр';
  document.title = place.title + ' / Табло выдачи';
  const ready = data.ready.map(o => o.number);
  const fresh = new Set(shown ? ready.filter(n => !shown.has(n)) : []);
  if (fresh.size && started) beep('ready');
  shown = new Set(ready);
  list($('bdPreparing'), data.preparing, 'Пока пусто');
  list($('bdReady'), data.ready, 'Готовых заказов нет', fresh);
  $('bdPrepCount').textContent = data.preparing.length;
  $('bdReadyCount').textContent = data.ready.length;
  tick();
}

async function load() {
  try {
    const response = await fetch(base, { cache: 'no-store' });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error?.message || 'Табло недоступно');
    render(data);
    return true;
  } catch (error) {
    if (!shown) $('bdWhere').textContent = error.message || 'Нет связи с сервером';
    return false;
  }
}

function offline(on) {
  $('bdOffline').hidden = !on;
  clearInterval(fallback);
  fallback = on ? setInterval(load, 10000) : null;
}

function connect() {
  source?.close();
  source = new EventSource(base + '/stream');
  source.addEventListener('board', event => {
    offline(false);
    render(JSON.parse(event.data));
  });
  source.addEventListener('error', () => {
    if (source.readyState === EventSource.CLOSED) {
      offline(true);
      setTimeout(connect, 5000);
    } else {
      offline(true);
    }
  });
}

$('bdStart').onclick = async () => {
  const result = await startShift();
  started = true;
  const button = $('bdStart');
  button.setAttribute('aria-pressed', 'true');
  button.querySelector('span').textContent = result.awake ? 'Показ идёт' : 'Показ идёт / экран может погаснуть';
  if (!document.fullscreenElement && document.fullscreenEnabled) document.documentElement.requestFullscreen().catch(() => {});
};
$('bdFull').hidden = !document.fullscreenEnabled;
$('bdFull').onclick = () => document.fullscreenElement
  ? document.exitFullscreen()
  : document.documentElement.requestFullscreen().catch(() => {});

if (!/^[a-z0-9-]{1,32}$/.test(cafe)) {
  $('bdWhere').textContent = 'Неизвестная точка выдачи. Откройте табло из панели сотрудника.';
} else {
  setInterval(tick, 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  load().then(() => connect());
}
