// Старые билеты и ответы сервера могут содержать прежние разделители и знак минуса.
export const foodText = value => String(value ?? '').replace(/[\u2013\u2014\u2212]/g, '-').replaceAll('\u00b7', '/');

export function splitPlace(value) {
  const text = foodText(value);
  const match = text.match(/^(.+?)\s*(?:\/\s*|\()(-?\d+) этаж\)?$/);
  return match ? { name: match[1], floor: match[2] } : { name: text, floor: '' };
}

export function pickupPlace(place, campusId) {
  const { name, floor: suffix } = splitPlace(place.cafe_name || place.name);
  const floor = foodText(place.floor ?? suffix);
  // В старых офлайн-билетах нет названия. Идентификаторы этажей повторяются в разных корпусах.
  const unik = place.point_id === 'unik' || name === 'Юник' || (campusId === 'v78' &&
    (['floor-1', 'floor-minus-1'].includes(place.cafe_id || place.id) || (!name && ['А', 'Б'].includes(place.counter))));
  const label = unik ? 'Юник' : name;
  const counter = !unik && place.counter;
  return {
    name: label || 'Точка выдачи',
    detail: counter ? 'Стойка ' + counter + ', этаж ' + floor : 'Этаж ' + floor,
    title: unik ? 'Юник (' + floor + ' этаж)' : [label, counter && 'стойка ' + counter].filter(Boolean).join(' / '),
    address: [label, 'этаж ' + floor, counter && 'стойка ' + counter].filter(Boolean).join(', '),
  };
}
