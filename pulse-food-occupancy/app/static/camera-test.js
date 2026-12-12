// Локальная проверка не привязана к выбранной столовой.
const dialog = document.getElementById('cameraDialog');
const part = name => dialog.querySelector('#camera' + name);
const video = part('Video'), still = part('Still'), stage = part('Stage'), boxes = part('Boxes');
const count = part('Count'), status = part('Status'), file = part('File');
const flip = part('Flip'), toggle = part('Toggle');
let session, usingCamera = false;

const release = stream => stream?.getTracks().forEach(track => track.stop());
function stop(message = 'Камера выключена') {
  session?.abort();
  session = null;
  usingCamera = false;
  release(video.srcObject);
  video.srcObject = null;
  flip.onclick = null;
  if (still.src) URL.revokeObjectURL(still.src);
  still.removeAttribute('src');
  video.hidden = still.hidden = flip.hidden = true;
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
  while (!signal.aborted && dialog.open) {
    const width = live ? video.videoWidth : source.width;
    const height = live ? video.videoHeight : source.height;
    if (!width || !height) throw new Error('Не удалось получить кадр.');
    const scale = Math.min(1, 960 / Math.max(width, height));
    frame.width = Math.max(1, Math.round(width * scale));
    frame.height = Math.max(1, Math.round(height * scale));
    stage.style.aspectRatio = `${frame.width} / ${frame.height}`;
    context.drawImage(source, 0, 0, frame.width, frame.height);
    const jpeg = await new Promise(done => frame.toBlob(done, 'image/jpeg', 0.8));
    if (signal.aborted || !dialog.open) return;
    if (!jpeg || jpeg.size > 1_000_000) throw new Error('Не удалось подготовить кадр.');
    if (!live) {
      still.src = URL.createObjectURL(jpeg);
      still.hidden = false;
    }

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
      count.textContent = String(result.count);
      status.textContent = live ? 'Камера работает' : 'Фото обработано';
      drawBoxes(result.boxes, frame.width, frame.height, mirror);
    } finally {
      clearTimeout(timeout);
    }
    if (!live) return;
    // Один запрос за раз, с паузой между кадрами.
    await new Promise(done => setTimeout(done, 340));
  }
}

async function connect(signal, deviceId) {
  const devices = navigator.mediaDevices;
  if (!devices?.getUserMedia) throw new Error('Камера недоступна в этом браузере. Выберите фото.');
  const camera = deviceId ? { deviceId: { exact: deviceId } } : { facingMode: 'user' };
  const stream = await devices.getUserMedia({ audio: false, video: { ...camera, width: { ideal: 960 } } });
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
