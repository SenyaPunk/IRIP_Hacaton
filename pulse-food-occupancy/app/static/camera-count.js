// Убирает одиночный пропуск или ложную находку. Каждый запуск камеры начинает историю заново.
export function createLiveCountFilter() {
  let counts = [];
  let lastFrameTime = -Infinity;
  return (count, frameTime) => {
    if (frameTime - lastFrameTime > 2000) counts = [count, count];
    lastFrameTime = frameTime;
    counts.push(count);
    if (counts.length > 3) counts.shift();
    return [...counts].sort((a, b) => a - b)[1];
  };
}

// Подсказка действует только до следующего кадра и не переносится между камерами.
export function createLiveProfile() {
  let slow = 0, fast = 0, edge = 800;
  return (boxes = [], elapsed) => {
    const crowded = boxes.filter(b => b.w * b.h <= 0.035 && b.confidence >= 0.25).length >= 10;
    if (crowded) {
      slow = fast = 0;
      edge = 800;
      return { edge: 960, quality: 0.85, crowded };
    }
    slow = elapsed > 260 ? slow + 1 : 0;
    fast = elapsed < 120 ? fast + 1 : 0;
    if (slow >= 3) edge = 640;
    if (fast >= 8) edge = 800;
    return { edge, quality: 0.80, crowded };
  };
}
