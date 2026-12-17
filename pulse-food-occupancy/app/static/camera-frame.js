// Запись в точку использует сессию сотрудника. Отдельная проверка камеры анонимна.
export function sendCameraFrame({ record, live, crowded, jpeg, signal }) {
  const body = new FormData();
  body.append('file', jpeg, 'frame.jpg');
  const path = record
    ? `/api/canteens/${record.canteenId}/count/frame?target=${record.target}`
    : `/api/camera-test/count?mode=${live ? 'live' : 'photo'}`;
  return fetch(path + (crowded ? '&crowded=1' : ''), {
    method: 'POST', body, signal, mode: 'same-origin', redirect: 'error',
    credentials: record ? 'same-origin' : 'omit',
    headers: record?.token ? { Authorization: 'Bearer ' + record.token } : {},
  });
}
