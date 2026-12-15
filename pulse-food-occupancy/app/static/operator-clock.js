import { serverClock, time, timestamp } from './moscow-time.js';

// Время заказов общее для всех точек корпуса. Замеры камер живут по своим часам.
export function operatorClock(api) {
  const get = id => document.getElementById(id);
  const panel = get('operatorClock'), form = get('clockForm'), field = get('orderTime');
  const status = get('clockStatus'), restore = get('restoreTime'), hint = get('clockHint');
  let campusId, revision = 0, ticker;

  function show(data) {
    const clock = serverClock();
    clock.sync(data);
    const until = data.temporary_until;
    const expires = performance.now() + timestamp(until) - timestamp(data.real_now);
    restore.hidden = !until;
    status.classList.toggle('active', !!until);
    hint.textContent = until
      ? `До ${time(until)} МСК все заказы и табло корпуса работают по тестовому времени.`
      : 'На один час для всех заказов и табло корпуса. Время замеров камер не изменится.';
    function tick() {
      status.textContent = until ? 'Тест ' + time(clock.now()) : 'Сейчас ' + time(clock.now()) + ' МСК';
    }
    tick();
    ticker = setInterval(() => {
      if (until && performance.now() >= expires) load();
      else tick();
    }, 1000);
  }

  async function load(change) {
    const id = campusId, request = ++revision;
    clearInterval(ticker);
    for (const input of form.elements) input.disabled = true;
    hint.classList.remove('error');
    try {
      const path = 'operator/clock/' + encodeURIComponent(id);
      const data = change ? await api(path, 'POST', change) : await api(path);
      if (change) document.dispatchEvent(new CustomEvent('order-clock', { detail: { id, data } }));
      if (revision !== request) return;
      if (!change && data.temporary_until) field.value = time(data.server_now);
      show(data);
    } catch (error) {
      if (revision !== request) return;
      status.textContent = '';
      hint.textContent = error.message;
      hint.classList.add('error');
    } finally {
      if (revision === request) for (const input of form.elements) input.disabled = false;
    }
  }

  form.onsubmit = event => {
    event.preventDefault();
    load({ time: field.value });
  };
  restore.onclick = () => load({ time: null });
  get('operator').addEventListener('close', () => select(null));
  function select(campus) {
    if (campusId === campus?.id) return;
    clearInterval(ticker);
    revision++;
    campusId = campus?.id;
    panel.hidden = !campus;
    if (!campus) return;
    form.reset();
    restore.hidden = true;
    get('orderClockTitle').textContent = 'Время заказов (' + campus.code + ')';
    hint.textContent = '';
    status.textContent = 'Загрузка…';
    load();
  }
  return select;
}
