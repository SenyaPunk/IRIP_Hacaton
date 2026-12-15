// Сканер QR-кода камерой ноутбука, планшета или телефона кассира. Где браузер умеет BarcodeDetector
// (Chrome на macOS и Android), используем его. В Windows, Linux, Firefox и Safari читаем кадр встроенной
// библиотекой jsQR, поэтому кнопка работает на любом ноутбуке. Кадры не сохраняются и никуда не отправляются:
// на сервер уходит только текст QR-кода.
let jsQRLoading = null;

function loadJsQR() {
  if (globalThis.jsQR) return Promise.resolve(globalThis.jsQR);
  jsQRLoading ??= new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = '/static/vendor/jsQR.js';
    script.onload = () => resolve(globalThis.jsQR);
    script.onerror = () => {
      jsQRLoading = null;
      reject(new Error('Не удалось загрузить сканер QR. Обновите страницу.'));
    };
    document.head.append(script);
  });
  return jsQRLoading;
}

async function nativeDetector() {
  if (!globalThis.BarcodeDetector) return null;
  try {
    const formats = await globalThis.BarcodeDetector.getSupportedFormats?.();
    if (formats && !formats.includes('qr_code')) return null;
    return new globalThis.BarcodeDetector({ formats: ['qr_code'] });
  } catch {
    return null;
  }
}

export function cameraAvailable() {
  return Boolean(globalThis.isSecureContext && navigator.mediaDevices?.getUserMedia);
}

export async function listCameras() {
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    return devices.filter(d => d.kind === 'videoinput')
      .map((d, i) => ({ id: d.deviceId, label: d.label || 'Камера ' + (i + 1) }));
  } catch {
    return [];
  }
}

export function cameraError(error) {
  switch (error?.name) {
    case 'NotAllowedError': case 'SecurityError':
      return 'Браузер не дал доступ к камере. Разрешите камеру для этого сайта и попробуйте снова.';
    case 'NotFoundError': case 'OverconstrainedError':
      return 'Камера не найдена. Подключите веб-камеру или введите номер заказа и код.';
    case 'NotReadableError':
      return 'Камера занята другой программой. Закройте её и попробуйте снова.';
    default:
      return error?.message || 'Не удалось включить камеру.';
  }
}

/** Включить камеру в элементе video и ждать QR-код. result - текст кода или null, stop() - выключить камеру. */
export function scanQr(video, { deviceId } = {}) {
  let active = true;
  let stream = null;
  const stop = () => {
    active = false;
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    video.srcObject = null;
  };
  const result = (async () => {
    const constraints = deviceId
      ? { deviceId: { exact: deviceId } }
      : { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } };
    stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: constraints });
    if (!active) return null;
    video.muted = true;
    video.playsInline = true;
    video.srcObject = stream;
    await video.play();
    // Камеру ноутбука показываем зеркально: так удобнее поднести телефон с кодом.
    const facing = stream.getVideoTracks()[0]?.getSettings?.().facingMode;
    video.classList.toggle('os-mirror', facing !== 'environment');
    const native = await nativeDetector();
    const decode = native ? null : await loadJsQR();
    const canvas = document.createElement('canvas');
    const context = canvas.getContext('2d', { willReadFrequently: true });
    while (active) {
      if (video.readyState >= 2 && video.videoWidth) {
        if (native) {
          const [hit] = await native.detect(video).catch(() => []);
          if (hit?.rawValue) return hit.rawValue;
        } else {
          const scale = Math.min(1, 720 / Math.max(video.videoWidth, video.videoHeight));
          canvas.width = Math.round(video.videoWidth * scale);
          canvas.height = Math.round(video.videoHeight * scale);
          context.drawImage(video, 0, 0, canvas.width, canvas.height);
          const frame = context.getImageData(0, 0, canvas.width, canvas.height);
          const hit = decode(frame.data, frame.width, frame.height, { inversionAttempts: 'attemptBoth' });
          if (hit?.data) return hit.data;
        }
      }
      await new Promise(resolve => setTimeout(resolve, 140));
    }
    return null;
  })().finally(stop);
  return { result, stop };
}
