// Живые обновления по потоку событий сервера (SSE). Поток читается через fetch: EventSource не умеет
// передавать заголовки входа сотрудника. После обрыва подключаемся снова с паузой до 15 секунд.
// Пока потока нет, экраны продолжают обновляться по таймеру, поэтому обрыв ничего не ломает.
export function parseEvents(buffer) {
  const events = [];
  let rest = buffer.replace(/\r\n/g, '\n');
  let index;
  while ((index = rest.indexOf('\n\n')) >= 0) {
    const block = rest.slice(0, index);
    rest = rest.slice(index + 2);
    let kind = 'message';
    const data = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) kind = line.slice(6).trim();
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
    }
    if (!data.length) continue;
    try {
      events.push({ kind, data: JSON.parse(data.join('\n')) });
    } catch { /* Неполное или чужое событие пропускаем. */ }
  }
  return { events, rest };
}

export function liveStream(url, { headers = {}, onEvent, onState, signal }) {
  let delay = 1000;
  const wait = ms => new Promise(resolve => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener('abort', () => { clearTimeout(timer); resolve(); }, { once: true });
  });
  (async () => {
    while (!signal.aborted) {
      let fatal = false;
      try {
        const response = await fetch(url, {
          headers: { Accept: 'text/event-stream', ...headers }, cache: 'no-store', signal,
        });
        if (!response.ok || !response.body) {
          fatal = response.status >= 400 && response.status < 500 && response.status !== 429;
          throw new Error('stream ' + response.status);
        }
        onState?.(true);
        delay = 1000;
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = '';
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          const parsed = parseEvents(buffer + value);
          buffer = parsed.rest;
          for (const event of parsed.events) onEvent(event);
        }
      } catch { /* Обрыв, сервер перезапущен или вкладка закрыта. */ }
      if (signal.aborted) return;
      onState?.(false);
      if (fatal) return;              // нет входа или доступа: ждать бесполезно, работает таймер
      await wait(delay);
      delay = Math.min(delay * 2, 15000);
    }
  })();
}
