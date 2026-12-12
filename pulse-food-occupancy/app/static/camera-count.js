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
