"""Хаб событий (шаг 10): одно соединение psycopg с autocommit слушает каналы order_events и demo_clock
и раскладывает события по очередям подписчиков SSE — по студенту, кафе или всем.

NOTIFY не хранится: после переподключения хаб рассылает всем resync, и экраны перечитывают данные сами.
Экран, который не успевает, получает вместо сотни старых событий одно resync (очередь очищается).
"""

import asyncio
import json
import logging

import psycopg

from preorder import clock

log = logging.getLogger("hub")

QUEUE_SIZE = 100
RECONNECT_SECONDS = 2
RESYNC = {"kind": "resync"}


class Hub:
    def __init__(self) -> None:
        self.subscribers: list[tuple[dict, asyncio.Queue]] = []       # пары (фильтр, очередь)
        self.connected = asyncio.Event()
        self.generation = 0                     # растёт с каждым событием: общий снимок табло после него устарел

    def subscribe(self, **flt) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.subscribers.append((flt, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers = [(f, q) for f, q in self.subscribers if q is not queue]

    @staticmethod
    def deliver(queue: asyncio.Queue, event: dict) -> None:
        if queue.full():                        # экран не успевает: старые события уже неважны —
            while not queue.empty():            # очищаем очередь и кладём одно «перечитай всё»
                queue.get_nowait()
            event = RESYNC
        queue.put_nowait(event)

    def publish(self, event: dict) -> None:
        """Событие подписчикам, чей фильтр совпал; broadcast — всем."""
        self.generation += 1
        for flt, queue in self.subscribers:
            if event.get("broadcast") or all(event.get(k) == v for k, v in flt.items()):
                self.deliver(queue, event)

    def resync_all(self) -> None:
        self.generation += 1
        for _, queue in self.subscribers:
            self.deliver(queue, RESYNC)

    @staticmethod
    def _listen(dsn: str) -> psycopg.Connection:
        # Psycopg AsyncConnection несовместим с Windows ProactorEventLoop.
        # Обычное соединение обслуживаем вне цикла FastAPI на всех ОС.
        conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
        try:
            conn.execute("LISTEN order_events")
            conn.execute("LISTEN demo_clock")
        except Exception:
            conn.close()
            raise
        return conn

    @staticmethod
    def _receive(conn: psycopg.Connection) -> list:
        return list(conn.notifies(timeout=0.25, stop_after=1))

    async def run(self, dsn: str, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                with await asyncio.to_thread(self._listen, dsn) as conn:
                    clock.invalidate()
                    self.connected.set()
                    self.resync_all()
                    while not stop.is_set():
                        for note in await asyncio.to_thread(self._receive, conn):
                            if note.channel == "demo_clock":
                                await self.publish_clock()
                            else:
                                self.publish(json.loads(note.payload))
            except psycopg.OperationalError:
                self.connected.clear()
                log.warning("Хаб событий без соединения, повтор через %s с", RECONNECT_SECONDS)
                try:
                    await asyncio.wait_for(stop.wait(), RECONNECT_SECONDS)
                except TimeoutError:
                    pass

    async def publish_clock(self) -> None:
        """Часы демо сменились: всем экранам — новое «сейчас» и скорость для таймеров."""
        clock.invalidate()
        server_now, speed = await asyncio.to_thread(lambda: (clock.now().isoformat(), clock.speed()))
        self.publish({"kind": "clock", "broadcast": True, "server_now": server_now, "clock_speed": speed})
