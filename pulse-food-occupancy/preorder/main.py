"""Приложение API: настройки, единое время, формат ошибок и маршруты.

Uvicorn создаёт приложение фабрикой (uvicorn preorder.main:create_app --factory), поэтому импорт модуля
ничего не подключает и не читает окружение: тесты собирают приложение со своими настройками.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from preorder import clock
from preorder.api import (admin, assortment, board, demo, health, kitchen, me, occupancy, orders, payments, pickup,
                          streams, student)
from preorder.config import Settings, get_settings
from preorder.db import make_engine, make_sessionmaker, psycopg_dsn
from preorder.errors import install_error_handlers
from preorder.events.hub import Hub
from preorder.nul_guard import RejectNul
from preorder.payments import make_provider

LISTEN_WAIT_SECONDS = 5     # столько старт API ждёт LISTEN order_events; дальше часы перечитываются раз в 2 секунды

log = logging.getLogger("api")


def create_app(settings: Settings | None = None, *, allow_demo_clock: bool = True) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)

    # Учебная оплата работает и с настоящими часами. В пилоте даже старая запись
    # demo_clock не должна менять время обработки заказов и время на табло.
    use_demo_clock = settings.demo_mode and allow_demo_clock
    campus_clock = clock.Clock(clock.demo_state_loader(engine) if use_demo_clock else lambda: None)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Один LISTEN на корпус получает и часы демо, и события заказов.
        stop = asyncio.Event()
        with clock.use(campus_clock):
            task = asyncio.create_task(app.state.hub.run(psycopg_dsn(settings.database_url), stop))
        try:
            try:
                await asyncio.wait_for(app.state.hub.connected.wait(), LISTEN_WAIT_SECONDS)
            except TimeoutError:
                log.warning("LISTEN ещё не готов, экраны получат resync после подключения")
            yield
        finally:
            stop.set()
            try:
                await task
            finally:
                await asyncio.to_thread(engine.dispose)

    app = FastAPI(
        title="Питание в «Пульсе МИРЭА»",
        # документация идёт через Nginx под префиксом API и открыта только в демо (раздел 17)
        docs_url="/api/v1/docs" if settings.demo_mode else None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json" if settings.demo_mode else None,
        lifespan=lifespan,
    )
    app.state.clock = campus_clock
    app.add_middleware(clock.CampusClock, instance=campus_clock)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.provider = make_provider(settings, engine)
    app.state.hub = Hub()
    app.state.boards = streams.BoardSnapshots(app.state.hub, lambda cafe_id: streams.board_snapshot(engine, cafe_id))
    install_error_handlers(app)
    app.add_middleware(RejectNul)               # NUL в запросе — 422 до маршрутов (иначе 500 от драйвера БД)
    app.include_router(health.router)
    app.include_router(student.router)
    app.include_router(orders.router)
    app.include_router(payments.router)
    app.include_router(admin.router)
    app.include_router(kitchen.router)
    app.include_router(pickup.router)
    app.include_router(board.router)
    app.include_router(streams.router)
    app.include_router(me.router)
    app.include_router(occupancy.router)
    app.include_router(assortment.router)
    if settings.demo_mode:
        app.include_router(demo.router)
    return app
