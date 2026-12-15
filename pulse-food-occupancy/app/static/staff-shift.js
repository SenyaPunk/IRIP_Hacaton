// «Начать смену» на кухне, выдаче и табло: браузер разрешает звук только после нажатия на странице,
// а Wake Lock не даёт ноутбуку или планшету уснуть. Когда вкладка снова видна, блокировку берём заново.
let shift = null;

async function takeWakeLock(current) {
  if (!('wakeLock' in navigator) || document.visibilityState !== 'visible' || current.lock || current.requesting) return;
  current.requesting = true;
  try {
    const lock = await navigator.wakeLock.request('screen');
    // Сотрудник мог выйти из кабинета, пока браузер обрабатывал запрос.
    if (shift !== current || document.visibilityState !== 'visible') {
      await lock.release();
      return;
    }
    current.lock = lock;
    lock.addEventListener('release', () => {
      if (current.lock === lock) current.lock = null;
    }, { once: true });
  } catch {
    current.lock = null;              // браузер не разрешил, например при низком заряде
  } finally {
    current.requesting = false;
  }
}

function retake() {
  if (shift) takeWakeLock(shift);
}

export async function startShift() {
  if (!shift) {
    shift = { audio: null, lock: null, requesting: false };
    document.addEventListener('visibilitychange', retake);
  }
  const current = shift;
  try {
    current.audio ??= new AudioContext();
    await current.audio.resume();
  } catch {
    // Смену можно начать и без звука.
  }
  if (current === shift) await takeWakeLock(current);
  if (current === shift) beep();
  return { sound: current.audio?.state === 'running', awake: current.lock !== null };
}

export function endShift() {
  const current = shift;
  shift = null;
  if (!current) return;
  document.removeEventListener('visibilitychange', retake);
  current.lock?.release().catch(() => {});
  current.audio?.close().catch(() => {});
}

export function shiftStarted() {
  return Boolean(shift);
}

/** Короткий сигнал: два тона «новый заказ», три восходящих - «заказ готов». */
export function beep(kind = 'new') {
  const audio = shift?.audio;
  if (!audio || audio.state !== 'running') return;
  const now = audio.currentTime;
  const tones = kind === 'ready' ? [[0, 660], [0.16, 880], [0.32, 1320]] : [[0, 880], [0.18, 1320]];
  for (const [offset, frequency] of tones) {
    const oscillator = audio.createOscillator();
    const gain = audio.createGain();
    oscillator.frequency.value = frequency;
    gain.gain.setValueAtTime(0.2, now + offset);
    gain.gain.exponentialRampToValueAtTime(0.001, now + offset + 0.15);
    oscillator.connect(gain).connect(audio.destination);
    oscillator.start(now + offset);
    oscillator.stop(now + offset + 0.16);
  }
}
