// Время выдачи, история заказов, графики и табло используют один календарный день.
const timeZone = 'Europe/Moscow';
const clock = new Intl.DateTimeFormat('ru-RU', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const date = new Intl.DateTimeFormat('ru-RU', { timeZone, day: 'numeric', month: 'long' });
const calendar = new Intl.DateTimeFormat('sv-SE', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' });

export function timestamp(value) {
  if (typeof value === 'number') return value;
  if (typeof value !== 'string') return NaN;
  // В старых записях нет часового пояса. Считаем их московскими, не сдвигая Z и явные смещения.
  if (/^\d{4}-\d\d-\d\d$/.test(value)) value += 'T00:00';
  if (/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(value)) value += '+03:00';
  return Date.parse(value);
}

export const time = value => clock.format(timestamp(value));
export const day = value => date.format(timestamp(value));
export const moscowDate = value => calendar.format(timestamp(value));
export const weekday = value => (new Date(moscowDate(value)).getUTCDay() + 6) % 7;

// Между ответами сервера таймеры идут по монотонным часам устройства.
export function serverClock() {
  let start, stamp, speed = 1;
  return {
    sync(data) {
      const current = timestamp(data.server_now);
      if (!Number.isFinite(current)) return;
      start = current;
      stamp = performance.now();
      speed = data.clock_speed ?? 1;
    },
    now: () => start === undefined ? Date.now() : start + (performance.now() - stamp) * speed,
    get synced() { return start !== undefined; },
    get speed() { return speed; },
  };
}
