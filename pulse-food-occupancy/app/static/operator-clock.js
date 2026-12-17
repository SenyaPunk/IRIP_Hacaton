import { serverClock, time, timestamp } from './moscow-time.js';

const clockHint = 'На один час для всех заказов и табло корпуса. Время замеров камер не изменится.';

export function operatorClock(api) {
  const get = id => document.getElementById(id);
  const panel = get('operatorClock'), form = get('clockForm'), field = get('orderTime'), speed = get('orderSpeed');
  const status = get('clockStatus'), restore = get('restoreTime'), hint = get('clockHint');
  let campusId, revision = 0, ticker;

  function show(data) {
    const clock = serverClock();
    clock.sync(data);
    // Ускоряются только часы заказов. Срок настройки всегда отсчитывается по реальному времени.
    const until = data.temporary_until;
    const expires = performance.now() + timestamp(until) - timestamp(data.real_now);
    restore.hidden = !until;
    status.classList.toggle('active', !!until);
    hint.textContent = until
      ? `До ${time(until)} МСК заказы и табло корпуса работают по тестовому времени. Время замеров камер не меняется.`
      : clockHint;
    const tick = () => {
      const current = time(clock.now());
      status.textContent = until ? 'Тест ' + current + (clock.speed !== 1 ? ' ×' + clock.speed : '') : 'Сейчас ' + current + ' МСК';
    };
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
      if (revision !== request) return;
      if (data.temporary_until) {
        field.value = time(data.server_now);
        if ([...speed.options].some(option => Number(option.value) === data.clock_speed)) speed.value = String(data.clock_speed);
      } else form.reset();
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
    load({ time: field.value, speed: Number(speed.value) });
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
    // Подсказка не пропадает на время загрузки: блоки ниже не прыгают.
    hint.textContent = clockHint;
    status.textContent = 'Загрузка…';
    load();
  }
  return select;
}
