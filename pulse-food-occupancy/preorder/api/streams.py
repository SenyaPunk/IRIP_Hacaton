"""Потоки SSE (шаг 10): «Мой заказ», кухня и стойка своего кафе, табло без входа и панель нагрузки.

Событие экран не применяет вручную, а перечитывает данные (TanStack Query): так он всегда показывает то, что
лежит в базе. При каждом подключении первым идёт resync, раз в 15 секунд — пинг, чтобы Nginx не закрыл
соединение. Токен проверяется без сессии БД: сессия не должна жить весь поток.

Табло открыто без входа, поэтому его поток отдаёт только снимок табло — номера и колонку «Готовится» /
«Можно забирать» с пометкой «к 12:40»: при подключении, после каждого события своего кафе и раз в 15 секунд
(приглашение истекает и интервал начинается без всяких событий). Снимок один на кафе для всех открытых табло
(BoardSnapshots): иначе любой, открыв сотню вкладок без входа, умножал бы запросы к базе на каждое событие.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from preorder import clock
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, require_role, token_user
from preorder.domain.shelves import board_view
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1", tags=["streams"])

PING_SECONDS = 15
HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
ORDER_FIELDS = ("kind", "order_id", "cafe_id", "number", "status")     # для экранов кафе: без данных студента


def sse(kind: str, data: dict) -> str:
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def only(fields: tuple[str, ...]) -> Callable[[dict], dict]:
    return lambda event: {k: event[k] for k in fields if k in event}


def staff_shape(event: dict) -> dict:
    """Экранам кафе — номер, статус и кафе; часам — новое «сейчас»; текстов push студенту там нет."""
    if event["kind"] == "clock":
        return event
    return only(ORDER_FIELDS)(event)


def stream(request: Request, flt: dict, shape: Callable[[dict], dict] = lambda e: e) -> StreamingResponse:
    hub = request.app.state.hub

    async def events() -> AsyncIterator[str]:
        queue = hub.subscribe(**flt)                # подписка внутри генератора: finally сработает всегда
        try:
            yield "retry: 3000\n\n"
            yield sse("resync", {})                 # при каждом подключении экран перечитывает данные
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=PING_SECONDS)
                    yield sse(event["kind"], shape(event))
                except TimeoutError:
                    yield ": ping\n\n"              # держит соединение через Nginx
        finally:
            hub.unsubscribe(queue)

    return StreamingResponse(events(), media_type="text/event-stream", headers=HEADERS)


@router.get("/me/stream")
async def my_stream(request: Request, user: TokenUser = Depends(token_user)) -> StreamingResponse:
    """Студент: статусы своих заказов, тексты уведомлений для баннера, часы демо."""
    return stream(request, {"user_id": user.id})


@router.get("/kitchen/stream")
async def kitchen_stream(request: Request,
                         user: TokenUser = Depends(require_role("cook", "cashier", "cafe_admin"))) -> StreamingResponse:
    """Кухня, стойка выдачи и задачи администратора своего кафе."""
    return stream(request, {"kind": "order", "cafe_id": user.cafe_id}, staff_shape)


@router.get("/admin/load/stream")
async def load_stream(request: Request,
                      user: TokenUser = Depends(require_role("service_admin", "cafe_admin"))) -> StreamingResponse:
    """Панель нагрузки: администратор сервиса видит оба кафе, администратор кафе — своё."""
    flt = {"kind": "order"} if user.role == "service_admin" else {"kind": "order", "cafe_id": user.cafe_id}
    return stream(request, flt, staff_shape)


def board_snapshot(engine, cafe_id: str) -> dict:
    with Session(engine) as db:
        # После сна устройства или переподключения табло заново синхронизирует часы.
        return board_view(db, cafe_id, clock.now()) | timer_fields()


class BoardSnapshots:
    """Снимок табло, общий для всех открытых табло кафе в этом процессе API: сто экранов после события дают
    один запрос к базе, а не сто. Снимок годен, пока хаб не получил нового события, и не дольше секунды —
    так табло видит и события, и то, что меняется без событий (истёкшее приглашение, начавшийся интервал).
    Секунда меряется монотонными часами процесса: это срок кэша, а не время заказа."""

    TTL_SECONDS = 1.0

    def __init__(self, hub, load: Callable[[str], dict], timer: Callable[[], float] = time.monotonic):
        self.hub = hub
        self.load = load                        # cafe_id -> снимок; синхронный, идёт в пуле потоков
        self.timer = timer
        self.cached: dict[str, tuple[int, float, dict]] = {}     # кафе -> (поколение хаба, когда, снимок)
        self.locks: dict[str, asyncio.Lock] = {}

    async def get(self, cafe_id: str) -> dict:
        async with self.locks.setdefault(cafe_id, asyncio.Lock()):      # одновременно считает один экран
            generation = self.hub.generation    # событие во время подсчёта сделает снимок устаревшим
            hit = self.cached.get(cafe_id)
            if hit and hit[0] == generation and self.timer() - hit[1] < self.TTL_SECONDS:
                return hit[2]
            snapshot = await run_in_threadpool(self.load, cafe_id)
            self.cached[cafe_id] = (generation, self.timer(), snapshot)
            return snapshot


@router.get("/board/{cafe_id}/stream")
async def board_stream(cafe_id: str, request: Request) -> StreamingResponse:
    """Табло без входа: снимок с номерами при подключении, после событий своего кафе и раз в 15 секунд."""
    engine = request.app.state.engine

    def exists() -> bool:
        with engine.connect() as connection:
            return connection.execute(text("SELECT 1 FROM cafes WHERE id = :id"), {"id": cafe_id}).first() is not None

    if not await run_in_threadpool(exists):
        raise AppError("not_found", "Кафе не найдено")
    hub, boards = request.app.state.hub, request.app.state.boards

    async def events() -> AsyncIterator[str]:
        queue = hub.subscribe(cafe_id=cafe_id)
        try:
            yield "retry: 3000\n\n"
            yield sse("board", await boards.get(cafe_id))   # текущий список — сразу
            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(queue.get(), timeout=PING_SECONDS)
                    await asyncio.sleep(0.3)                 # пачку событий одного нажатия — одним снимком
                    while not queue.empty():
                        queue.get_nowait()
                except TimeoutError:
                    pass
                yield sse("board", await boards.get(cafe_id))
        finally:
            hub.unsubscribe(queue)

    return StreamingResponse(events(), media_type="text/event-stream", headers=HEADERS)
