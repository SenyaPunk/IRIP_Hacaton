"""Единственный источник времени. В демо его можно сдвинуть и ускорить.

Весь код берёт время из clock.now(). datetime.now(), date.today(), time.time() и now() в SQL запрещены
(make lint и CI): иначе в демо у процессов будет разное «сейчас».
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

from starlette.types import ASGIApp, Receive, Scope, Send
from sqlalchemy import text
from sqlalchemy.engine import Engine

MSK = ZoneInfo("Europe/Moscow")
OPERATOR_DURATION = timedelta(hours=1)
RELOAD_SECONDS = 2          # раз в 2 секунды перечитываем demo_clock на случай потерянного NOTIFY

DemoState = tuple[datetime, datetime, float]   # (anchor_real, anchor_demo, speed)


def real_now() -> datetime:
    """Настоящее время: для камер, срока push и токенов входа — они живут не по часам демо."""
    return datetime.now(UTC)


class Clock:
    """Часы процесса. Состояние демо держится в памяти и перечитывается не реже раза в 2 секунды."""

    def __init__(self, load_state: Callable[[], DemoState | None], real_now: Callable[[], datetime] = real_now):
        self._load_state = load_state      # читает (anchor_real, anchor_demo, speed) из demo_clock; None — обычные часы
        self._real_now = real_now
        self._state: DemoState | None = None
        self._loaded_at: float | None = None
        # Настройка оператора живёт в экземпляре корпуса и не переживает перезапуск.
        self._temporary: DemoState | None = None

    def set_temporary(self, value: wall_time | None, speed: float = 1) -> None:
        if value is None:
            self._temporary = None
            return
        real = self._real_now()
        start = datetime.combine(real.astimezone(MSK).date(), value, tzinfo=MSK)
        self._temporary = (real, start, speed)

    def temporary_until(self) -> datetime | None:
        state = self._temporary
        if state is None:
            return None
        end = state[0] + OPERATOR_DURATION
        return end.astimezone(MSK) if self._real_now() < end else None

    def _current_state(self) -> DemoState | None:
        temporary = self._temporary
        if temporary is not None and self._real_now() < temporary[0] + OPERATOR_DURATION:
            return temporary
        if self._loaded_at is None or time.monotonic() - self._loaded_at > RELOAD_SECONDS:
            self._state, self._loaded_at = self._load_state(), time.monotonic()
        return self._state

    def now(self) -> datetime:
        state = self._current_state()
        real = self._real_now()
        if state is None:                  # обычный режим
            return real.astimezone(MSK)
        anchor_real, anchor_demo, speed = state
        return (anchor_demo + (real - anchor_real) * speed).astimezone(MSK)

    def speed(self) -> float:
        """Скорость часов: экраны считают таймер как server_now + прошедшее × clock_speed."""
        state = self._current_state()
        return 1 if state is None else state[2]

    def invalidate(self) -> None:
        """Пришёл NOTIFY demo_clock: перечитать состояние при следующем вызове now()."""
        self._loaded_at = None


_clock: ContextVar[Clock] = ContextVar("preorder_clock", default=Clock(lambda: None))


def now() -> datetime:
    """Текущее время системы (в демо — время демо) в часовом поясе Москвы."""
    return _clock.get().now()


def speed() -> float:
    return _clock.get().speed()


def temporary_until() -> datetime | None:
    return _clock.get().temporary_until()


def invalidate() -> None:
    _clock.get().invalidate()


@contextmanager
def use(instance: Clock) -> Iterator[None]:
    """Отдельные часы каждого корпуса, включая anyio, asyncio.to_thread и фоновые задачи."""
    token = _clock.set(instance)
    try:
        yield
    finally:
        _clock.reset(token)


class CampusClock:
    def __init__(self, app: ASGIApp, instance: Clock):
        self.app, self.instance = app, instance

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with use(self.instance):
            await self.app(scope, receive, send)


def demo_state_loader(engine: Engine) -> Callable[[], DemoState | None]:
    """Состояние часов демо из таблицы demo_clock: одна строка или ни одной (обычное время)."""

    def load() -> DemoState | None:
        with engine.connect() as connection:
            row = connection.execute(text("SELECT anchor_real, anchor_demo, speed FROM demo_clock LIMIT 1")).first()
        return None if row is None else (row.anchor_real, row.anchor_demo, float(row.speed))

    return load
