// Два режима. Проверка камеры - локально, ничего не записывает. Камера устройства оператора -
// кадры уходят на сервер, сглаженное число записывается в выбранную точку питания.
import { createLiveCountFilter, createLiveProfile } from './camera-count.js?v=2';

const LIVE_SAMPLE_INTERVAL_MS = 85;
const RECORD_SAMPLE_INTERVAL_MS = 200;
const LIVE_STALE_FADE_MS = 1400;
const TRACK_HOLD_MS = 380;
const MAX_FRAME_EDGE = 1280;

const dialog = document.getElementById('cameraDialog');
const part = name => dialog.querySelector('#camera' + name);
const video = part('Video'), still = part('Still'), stage = part('Stage'), boxes = part('Boxes');
const count = part('Count'), status = part('Status'), file = part('File');
const flip = part('Flip'), toggle = part('Toggle');
const title = part('Title'), target = part('Target'), note = part('Note');
const upload = file.closest('label');
const TEST_NOTE = note.textContent;
let session, usingCamera = false, record = null;

function boxIoU(a, b) {
  const x1 = Math.max(a.x, b.x);
  const y1 = Math.max(a.y, b.y);
  const x2 = Math.min(a.x + a.w, b.x + b.w);
  const y2 = Math.min(a.y + a.h, b.y + b.h);
  const inter = Math.max(0, x2 - x1) * Math.max(0, y2 - y1);
  if (inter <= 0) return 0;
  const union = a.w * a.h + b.w * b.h - inter;
  return union > 0 ? inter / union : 0;
}

function centerDist(a, b) {
  const dx = (a.x + a.w / 2) - (b.x + b.w / 2);
  const dy = (a.y + a.h / 2) - (b.y + b.h / 2);
  return Math.hypot(dx, dy);
}

function makeRectEl() {
  const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
  rect.setAttribute('rx', '10');
  rect.setAttribute('fill', '#36e38a0e');
  rect.setAttribute('stroke', '#42f599');
  rect.setAttribute('stroke-width', '2');
  rect.setAttribute('vector-effect', 'non-scaling-stroke');
  return rect;
}

// 60 FPS сглаживание и трекинг рамок: убирает мерцание, телепортацию и резкое пропадание.
function createSmoothOverlay(svg) {
  let tracks = [];
  let rafId = null;
  let lastTick = 0;
  let lastUpdateAt = 0;
  let viewW = 1, viewH = 1;

  function applyRect(track) {
    const { x, y, w, h } = track.curr;
    track.el.setAttribute('x', (x * viewW).toFixed(2));
    track.el.setAttribute('y', (y * viewH).toFixed(2));
    track.el.setAttribute('width', Math.max(1, w * viewW).toFixed(2));
    track.el.setAttribute('height', Math.max(1, h * viewH).toFixed(2));
    track.el.setAttribute('opacity', track.opacity.toFixed(3));
  }

  function tick(now) {
    const dt = lastTick ? Math.min(0.1, (now - lastTick) / 1000) : 0.016;
    lastTick = now;
    const posAlpha = 1 - Math.exp(-18 * dt);
    const opAlpha = 1 - Math.exp(-14 * dt);
    const stale = lastUpdateAt > 0 && (now - lastUpdateAt) > LIVE_STALE_FADE_MS;

    const kept = [];
    for (const tr of tracks) {
      let targetOp = tr.targetOpacity;
      if (stale) {
        targetOp = 0;
      } else if (tr.missedSince !== null) {
        targetOp = (now - tr.missedSince) < TRACK_HOLD_MS ? 0.55 : 0;
      }

      tr.curr.x += (tr.target.x - tr.curr.x) * posAlpha;
      tr.curr.y += (tr.target.y - tr.curr.y) * posAlpha;
      tr.curr.w += (tr.target.w - tr.curr.w) * posAlpha;
      tr.curr.h += (tr.target.h - tr.curr.h) * posAlpha;
      tr.opacity += (targetOp - tr.opacity) * opAlpha;

      if (targetOp === 0 && tr.opacity < 0.03) {
        tr.el.remove();
      } else {
        applyRect(tr);
        kept.push(tr);
      }
    }
    tracks = kept;

    if (tracks.length > 0) {
      rafId = requestAnimationFrame(tick);
    } else {
      rafId = null;
      lastTick = 0;
    }
  }

  function ensureLoop() {
    if (rafId === null && tracks.length > 0) {
      lastTick = performance.now();
      rafId = requestAnimationFrame(tick);
    }
  }

  return {
    updateLive(detections, width, height, mirror) {
      const now = performance.now();
      lastUpdateAt = now;
      if (viewW !== width || viewH !== height) {
        viewW = width;
        viewH = height;
        svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
      }

      const incoming = detections.map(({ x, y, w, h }) => ({
        x: mirror ? 1 - x - w : x,
        y,
        w,
        h,
      }));

      // Жадное сопоставление по IoU + близости центров (для плавного ведения при быстром движении).
      const pairs = [];
      for (let ti = 0; ti < tracks.length; ti++) {
        for (let di = 0; di < incoming.length; di++) {
          const iou = boxIoU(tracks[ti].target, incoming[di]);
          const dist = centerDist(tracks[ti].target, incoming[di]);
          const proximity = Math.max(0, 1 - dist / 0.24);
          const score = iou + 0.35 * proximity;
          if (iou > 0.12 || dist < 0.16) {
            pairs.push({ ti, di, score });
          }
        }
      }
      pairs.sort((a, b) => b.score - a.score);

      const matchedTracks = new Set();
      const matchedDets = new Set();
      for (const { ti, di } of pairs) {
        if (matchedTracks.has(ti) || matchedDets.has(di)) continue;
        matchedTracks.add(ti);
        matchedDets.add(di);
        const tr = tracks[ti];
        tr.target = incoming[di];
        tr.missedSince = null;
        tr.targetOpacity = 1;
      }

      for (let ti = 0; ti < tracks.length; ti++) {
        if (!matchedTracks.has(ti) && tracks[ti].missedSince === null) {
          tracks[ti].missedSince = now;
        }
      }

      for (let di = 0; di < incoming.length; di++) {
        if (matchedDets.has(di)) continue;
        const det = incoming[di];
        const el = makeRectEl();
        const tr = {
          curr: { ...det },
          target: { ...det },
          opacity: 0.15,
          targetOpacity: 1,
          missedSince: null,
          el,
        };
        applyRect(tr);
        svg.appendChild(el);
        tracks.push(tr);
      }
      ensureLoop();
    },

    drawStatic(detections, width, height) {
      this.clear();
      viewW = width;
      viewH = height;
      svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
      const marks = detections.map(({ x, y, w, h }) => {
        const el = makeRectEl();
        el.setAttribute('x', (x * width).toFixed(2));
        el.setAttribute('y', (y * height).toFixed(2));
        el.setAttribute('width', Math.max(1, w * width).toFixed(2));
        el.setAttribute('height', Math.max(1, h * height).toFixed(2));
        el.setAttribute('opacity', '1');
        return el;
      });
      svg.replaceChildren(...marks);
    },

    clear() {
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
      lastTick = 0;
      lastUpdateAt = 0;
      tracks = [];
      svg.replaceChildren();
    },
  };
}

const overlay = createSmoothOverlay(boxes);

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
  overlay.clear();
  count.textContent = '-';
  status.textContent = message;
  toggle.textContent = 'Запустить';
}

async function analyze(source, signal, { mirror = false, original } = {}) {
  const live = source === video;
  const frame = document.createElement('canvas');
  const context = frame.getContext('2d');
  const encode = quality => new Promise(done => frame.toBlob(done, 'image/jpeg', quality));
  const filterCount = createLiveCountFilter();
  const nextProfile = createLiveProfile();
  let profile = nextProfile();

  while (!signal.aborted && dialog.open) {
    const width = live ? video.videoWidth : source.width;
    const height = live ? video.videoHeight : source.height;
    if (!width || !height) throw new Error('Не удалось получить кадр.');
    const scale = Math.min(1, (live ? profile.edge : MAX_FRAME_EDGE) / Math.max(width, height));
    const frameWidth = Math.max(1, Math.round(width * scale));
    const frameHeight = Math.max(1, Math.round(height * scale));
    if (frame.width !== frameWidth || frame.height !== frameHeight) {
      frame.width = frameWidth;
      frame.height = frameHeight;
    }
    stage.style.aspectRatio = `${frameWidth} / ${frameHeight}`;
    const capturedAt = performance.now();
    context.drawImage(source, 0, 0, frame.width, frame.height);
    // У подходящего JPEG сохраняем детали дальнего ряда без повторного сжатия.
    const useOriginal = !live && scale === 1 && original?.type === 'image/jpeg' && original.size <= 1_000_000;
    let jpeg = useOriginal ? original : await encode(live ? profile.quality : 0.87);
    if (jpeg?.size > 1_000_000) jpeg = await encode(0.68);
    if (signal.aborted || !dialog.open) return;
    if (!jpeg || jpeg.size > 1_000_000) throw new Error('Не удалось подготовить кадр.');

    const body = new FormData();
    body.append('file', jpeg, 'frame.jpg');
    const timeout = setTimeout(() => {
      if (!signal.aborted) stop('Сервер не ответил. Попробуйте ещё раз.');
    }, 15000);
    try {
      const crowded = profile.crowded ? '&crowded=1' : '';
      const endpoint = record
        ? `/api/canteens/${record.canteenId}/count/frame?target=${record.target}${crowded}`
        : `/api/camera-test/count?mode=${live ? 'live' : 'photo'}${crowded}`;
      const headers = record?.token ? { Authorization: 'Bearer ' + record.token } : {};
      const response = await fetch(endpoint, {
        method: 'POST', body, signal, headers, mode: 'same-origin', redirect: 'error', credentials: 'omit',
      });
      if (!response.ok) {
        const detail = await response.json().then(r => r.detail).catch(() => null);
        if (response.status === 401) throw new Error('Сессия завершилась. Войдите снова.');
        if (response.status === 404 && !record) throw new Error('Проверка камеры отключена.');
        throw new Error(typeof detail === 'string' ? detail : 'Сервер не смог обработать кадр.');
      }
      const result = await response.json();
      if (signal.aborted || !dialog.open) return;

      const elapsed = performance.now() - capturedAt;
      if (live && record) {
        count.textContent = String(result.recorded);
        status.textContent = record.target === 'queue'
          ? `Записано в точку: в очереди ${result.queue ?? result.recorded}`
          : `Записано в точку: занято ${result.occupied} из ${result.capacity}`;
        overlay.updateLive(result.boxes, frameWidth, frameHeight, mirror);
        profile = nextProfile(result.boxes, elapsed);
      } else if (live) {
        count.textContent = String(filterCount(result.count, capturedAt));
        status.textContent = 'Камера работает';
        overlay.updateLive(result.boxes, frameWidth, frameHeight, mirror);

        profile = nextProfile(result.boxes, elapsed);
      } else {
        still.width = frameWidth;
        still.height = frameHeight;
        still.getContext('2d').drawImage(frame, 0, 0);
        still.hidden = false;
        count.textContent = String(result.count);
        status.textContent = 'Фото обработано';
        overlay.drawStatic(result.boxes, frameWidth, frameHeight);
      }
    } finally {
      clearTimeout(timeout);
    }
    if (!live) return;
    const delay = (record ? RECORD_SAMPLE_INTERVAL_MS : LIVE_SAMPLE_INTERVAL_MS) - (performance.now() - capturedAt);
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
  await analyze(video, signal, { mirror });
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
      try { await analyze(image, signal, { original: photo }); } finally { image.close(); }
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
dialog.addEventListener('close', () => {
  if (dialog.open) return;
  stop();
  const done = record?.onClose;
  record = null;
  done?.();
});
document.addEventListener('visibilitychange', () => { if (document.hidden && session) stop(); });
window.addEventListener('pagehide', () => stop());

/**
 * Без параметров - локальная проверка камеры. С canteenId - камера устройства оператора:
 * число людей записывается в точку (target: hall - места в зале, queue - очередь у кассы).
 */
export function openCameraTest(options = null) {
  if (dialog.open) return;
  record = options?.canteenId ? options : null;
  title.textContent = record ? 'Камера этого устройства' : 'Тест камеры';
  target.hidden = !record;
  if (record) {
    const what = record.target === 'queue' ? 'людей в очереди' : 'занятые места';
    target.textContent = `Считаем ${what} / ${record.name}`;
  }
  note.textContent = record
    ? 'Кадры не сохраняются: сервер возвращает только число людей и рамки. В прогноз попадает один замер в минуту.'
    : TEST_NOTE;
  upload.hidden = Boolean(record);
  dialog.showModal();
  start();
}
