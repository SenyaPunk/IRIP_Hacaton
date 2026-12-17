// «Начать смену» на кухне, выдаче и табло: браузер разрешает звук только после нажатия на странице,
// а Wake Lock не даёт ноутбуку или планшету уснуть. Когда вкладка снова видна, блокировку берём заново.
let audio = null;
let lock = null;
let wanted = false;

async function takeWakeLock() {
  if (!('wakeLock' in navigator) || document.visibilityState !== 'visible') return;
  try {
    lock = await navigator.wakeLock.request('screen');
    lock.addEventListener('release', () => { lock = null; });
  } catch {
    lock = null;                      // браузер не разрешил, например при низком заряде
  }
}

function retake() {
  if (wanted && document.visibilityState === 'visible' && !lock) takeWakeLock();
}

export async function startShift() {
  if (!wanted) document.addEventListener('visibilitychange', retake);
  wanted = true;
  try {
    audio = audio ?? new AudioContext();
    await audio.resume();
  } catch {
    audio = null;
  }
  await takeWakeLock();
  beep();
  return { sound: audio?.state === 'running', awake: lock !== null };
}

export function shiftStarted() {
  return wanted;
}

/** Короткий сигнал: два тона «новый заказ», три восходящих - «заказ готов». */
export function beep(kind = 'new') {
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
