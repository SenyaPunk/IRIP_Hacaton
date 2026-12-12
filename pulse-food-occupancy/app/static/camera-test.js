// Локальная проверка не привязана к выбранной столовой.
import { createLiveCountFilter } from './camera-count.js';

const LIVE_SAMPLE_INTERVAL_MS = 220;
const LIVE_BOX_MAX_AGE_MS = 500;
const MAX_FRAME_EDGE = 1280;
const FAST_LIVE_EDGE = 704; // Ниже порога обработки четырёх фрагментов на сервере.
const dialog = document.getElementById('cameraDialog');
const part = name => dialog.querySelector('#camera' + name);
const video = part('Video'), still = part('Still'), stage = part('Stage'), boxes = part('Boxes');
const count = part('Count'), status = part('Status'), file = part('File');
const flip = part('Flip'), toggle = part('Toggle');
let session, boxExpiry, usingCamera = false;

const release = stream => stream?.getTracks().forEach(track => track.stop());
function stop(message = 'Камера выключена') {
  session?.abort();
  session = null;
  usingCamera = false;
  release(video.srcObject);
  video.srcObject = null;
  flip.onclick = null;
  still.width = still.height = 1;
  video.hidden = still.hidden = flip.hidden = true;
  clearTimeout(boxExpiry);
  boxes.replaceChildren();
  count.textContent = '—';
  status.textContent = message;
  toggle.textContent = 'Запустить';
}

function drawBoxes(detections, width, height, mirror) {
  boxes.setAttribute('viewBox', `0 0 ${width} ${height}`);
  const marks = detections.map(({ x, y, w, h }) => {
    const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    const attrs = {
      x: (mirror ? 1 - x - w : x) * width, y: y * height,
      width: w * width, height: h * height, rx: 10,
      fill: '#36e38a0e', stroke: '#42f599', 'stroke-width': 2, 'vector-effect': 'non-scaling-stroke',
    };
    for (const [key, value] of Object.entries(attrs)) rect.setAttribute(key, value);
    return rect;
  });
  boxes.replaceChildren(...marks);
}

async function analyze(source, signal, mirror = false) {
  const live = source === video;
  const frame = document.createElement('canvas');
  const context = frame.getContext('2d');
  const encode = quality => new Promise(done => frame.toBlob(done, 'image/jpeg', quality));
  const filterCount = createLiveCountFilter();
  let maxEdge = MAX_FRAME_EDGE;
  let lateFrames = 0;
  while (!signal.aborted && dialog.open) {
    const width = live ? video.videoWidth : source.width;
    const height = live ? video.videoHeight : source.height;
    if (!width || !height) throw new Error('Не удалось получить кадр.');
    const scale = Math.min(1, maxEdge / Math.max(width, height));
    const frameWidth = Math.max(1, Math.round(width * scale));
    const frameHeight = Math.max(1, Math.round(height * scale));
    if (frame.width !== frameWidth || frame.height !== frameHeight) {
      frame.width = frameWidth;
      frame.height = frameHeight;
    }
    stage.style.aspectRatio = `${frameWidth} / ${frameHeight}`;
    const capturedAt = performance.now();
    context.drawImage(source, 0, 0, frame.width, frame.height);
    let jpeg = await encode(0.87);
    if (jpeg?.size > 1_000_000) jpeg = await encode(0.7);
    if (signal.aborted || !dialog.open) return;
    if (!jpeg || jpeg.size > 1_000_000) throw new Error('Не удалось подготовить кадр.');

    const body = new FormData();
    body.append('file', jpeg, 'frame.jpg');
    const timeout = setTimeout(() => {
      if (!signal.aborted) stop('Сервер не ответил. Попробуйте ещё раз.');
    }, 15000);
    try {
      const response = await fetch('/api/camera-test/count', {
        method: 'POST', body, signal, mode: 'same-origin', redirect: 'error', credentials: 'omit',
      });
      if (response.status === 404) throw new Error('Проверка камеры отключена.');
      if (!response.ok) throw new Error('Сервер не смог обработать кадр.');
      const result = await response.json();
      if (signal.aborted || !dialog.open) return;
      if (live) {
        count.textContent = String(filterCount(result.count, capturedAt));
        status.textContent = 'Камера работает';
        clearTimeout(boxExpiry);
        const remaining = LIVE_BOX_MAX_AGE_MS - (performance.now() - capturedAt);
        if (remaining > 0) {
          lateFrames = 0;
          drawBoxes(result.boxes, frameWidth, frameHeight, mirror);
          boxExpiry = setTimeout(() => boxes.replaceChildren(), remaining);
        } else {
          boxes.replaceChildren();
          // Уменьшаем только отправляемые кадры текущего потока. Видео остаётся в исходном разрешении.
          if (++lateFrames >= 2) maxEdge = FAST_LIVE_EDGE;
        }
      } else {
        still.width = frameWidth;
        still.height = frameHeight;
        still.getContext('2d').drawImage(frame, 0, 0);
        still.hidden = false;
        count.textContent = String(result.count);
        status.textContent = 'Фото обработано';
        drawBoxes(result.boxes, frameWidth, frameHeight, false);
      }
    } finally {
      clearTimeout(timeout);
    }
    if (!live) return;
    // Следующий запрос берёт самый свежий кадр. Пока сервер занят, видео продолжает играть.
    const delay = LIVE_SAMPLE_INTERVAL_MS - (performance.now() - capturedAt);
    if (delay > 0) await new Promise(done => setTimeout(done, delay));
  }
}

async function connect(signal, deviceId) {
  const devices = navigator.mediaDevices;
  if (!devices?.getUserMedia) throw new Error('Камера недоступна в этом браузере. Выберите фото.');
  const camera = deviceId ? { deviceId: { exact: deviceId } } : { facingMode: 'user' };
  const stream = await devices.getUserMedia({
    audio: false, video: { ...camera, width: { ideal: 1280 }, height: { ideal: 720 } },
  });
  // Запрос разрешения мог завершиться уже после закрытия или смены камеры.
  if (signal.aborted || !dialog.open || document.hidden) return release(stream);
  video.srcObject = stream;
  const track = stream.getVideoTracks()[0];
  const settings = track.getSettings();
  const mirror = settings.facingMode !== 'environment';
  track.addEventListener('ended', () => stop('Камера отключена.'), { signal });
  video.style.transform = mirror ? 'scaleX(-1)' : '';
  video.hidden = false;
  await video.play();
  if (signal.aborted) return;
  status.textContent = 'Подсчитываем людей…';
  if (devices.enumerateDevices) {
    const all = await devices.enumerateDevices().catch(() => []);
    if (signal.aborted) return;
    const cameras = all.filter(device => device.kind === 'videoinput' && device.deviceId);
    if (cameras.length > 1) {
      const index = cameras.findIndex(device => device.deviceId === (settings.deviceId || deviceId));
      const next = cameras[(Math.max(0, index) + 1) % cameras.length];
      flip.hidden = false;
      flip.onclick = () => start({ deviceId: next.deviceId });
    }
  }
  await analyze(video, signal, mirror);
}

const errors = {
  NotAllowedError: 'Нет доступа к камере. Разрешите доступ в браузере или выберите фото.',
  NotFoundError: 'Камера не найдена. Подключите её или выберите фото.',
  NotReadableError: 'Камера занята. Закройте другие приложения и повторите попытку.',
  OverconstrainedError: 'Выбранная камера недоступна. Попробуйте другую.',
  TypeError: 'Не удалось связаться с сервером. Повторите попытку.',
  InvalidStateError: 'Не удалось прочитать фото. Выберите другое.',
};

async function start({ photo, deviceId } = {}) {
  stop(photo ? 'Обрабатываем фото…' : 'Подключаем камеру…');
  session = new AbortController();
  usingCamera = !photo;
  const { signal } = session;
  try {
    if (photo) {
      const image = await createImageBitmap(photo);
      try { await analyze(image, signal); } finally { image.close(); }
    } else {
      toggle.textContent = 'Остановить';
      await connect(signal, deviceId);
    }
  } catch (error) {
    if (!signal.aborted) stop(errors[error.name] || error.message || 'Ошибка обработки кадра.');
  }
}

toggle.onclick = () => usingCamera ? stop() : start();
file.onchange = () => {
  const photo = file.files[0];
  file.value = '';
  if (photo && dialog.open) start({ photo });
};
part('Close').onclick = () => dialog.close();
dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
document.addEventListener('visibilitychange', () => { if (document.hidden && session) stop(); });
window.addEventListener('pagehide', () => stop());

export function openCameraTest() {
  if (dialog.open) return;
  dialog.showModal();
  start();
}
