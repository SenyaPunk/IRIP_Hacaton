"""Встроенный демостенд предзаказа. Каждый корпус имеет свою БД, ключи и часы."""

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import Engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from preorder import clock
from preorder.config import Settings
from preorder.demo.clock import reset_demo_clock
from preorder.domain.days import prepare_days
from preorder.main import create_app
from preorder.notify import vapid
from preorder.notify.push import WebPushChannel
from preorder.seed import CAMPUS_CANTEENS, seed
from preorder.worker.tasks import TICK_SECONDS, WorkerState, tick

# Alembic использует общий прокси alembic.context даже для разных подключений.
_migration_lock = Lock()
_vapid_lock = Lock()


def _secret(path: Path) -> str:
    """Стабильный ключ переживает перезапуск, код заказа по-прежнему действителен."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        secret = path.read_text(encoding="ascii").strip()
        if len(secret) < 32:
            raise ValueError(f"Повреждён ключ предзаказа {path.name}")
        return secret
    with os.fdopen(fd, "w", encoding="ascii") as output:
        secret = secrets.token_urlsafe(48)
        output.write(secret)
        return secret


def _vapid(secret_dir: Path) -> tuple[str, str]:
    """Ключи Web Push: из VAPID_PUBLIC_KEY и VAPID_PRIVATE_KEY или созданная при первом запуске пара стенда.

    FOOD_WEB_PUSH=0 выключает уведомления на экран блокировки: статусы по-прежнему видны в открытом приложении.
    """
    if os.environ.get("FOOD_WEB_PUSH", "1").strip() == "0":
        return "", ""
    try:
        import pywebpush  # noqa: F401 — без библиотеки отправка невозможна, кнопку не показываем
    except ImportError:
        return "", ""
    public, private = os.environ.get("VAPID_PUBLIC_KEY", "").strip(), os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if public and private:
        return public, private
    path = secret_dir / "vapid.json"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        saved = json.loads(path.read_text(encoding="ascii"))
        return saved["public"], saved["private"]
    public, private = vapid.generate()
    with os.fdopen(fd, "w", encoding="ascii") as output:
        json.dump({"public": public, "private": private}, output)
    return public, private


def _settings(database_url: str, secret_dir: Path, campus_id: str) -> Settings:
    if campus_id not in CAMPUS_CANTEENS:
        raise ValueError("Неизвестный корпус")
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql" or not url.database:
        raise ValueError("Для предзаказа нужна отдельная база PostgreSQL")
    secret_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    with _vapid_lock:                            # каталог стенда, общий для корпусов: одна подписка на сайт
        public, private = _vapid(secret_dir.parent)
    return Settings(
        database_url=url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False),
        demo_mode=True,
        payment_provider="simulator",
        simulator_auto_refunds=True,
        jwt_secret=_secret(secret_dir / f"{campus_id}.jwt.key"),
        code_secret=_secret(secret_dir / f"{campus_id}.pickup.key"),
        # Ключи общие для корпусов стенда: подписка браузера одна на сайт.
        vapid_public_key=public, vapid_private_key=private,
        vapid_subject=os.environ.get("VAPID_SUBJECT", "").strip(), occupancy_api_keys="",
    )


def migrate(engine: Engine) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations").replace("%", "%%"))
    with _migration_lock, engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "head")


def _prepare(app: FastAPI, campus_id: str) -> WorkerState:
    engine = app.state.engine
    migrate(engine)
    # При запуске, включая перезапуск после теста, готовим реальный московский день.
    # Управляемые часы можно включить только вручную после старта тестового стенда.
    with clock.use(clock.Clock(lambda: None)), Session(engine) as db, db.begin():
        reset_demo_clock(db)
        today = clock.now().date()
        seed(db, campus_id=campus_id)
        prepare_days(db, today)
    app.state.clock.invalidate()
    return WorkerState(prepared_day=today, provider=app.state.provider,
                       push=WebPushChannel(engine, app.state.settings))


async def _work(app: FastAPI, state: WorkerState, stop: asyncio.Event) -> None:
    with clock.use(app.state.clock):
        while not stop.is_set():
            await asyncio.to_thread(tick, app.state.engine, state)
            try:
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)
            except TimeoutError:
                pass


@asynccontextmanager
async def running(database_url: str, secret_dir: Path, campus_id: str = "v78", *,
                  allow_demo_clock: bool = False) -> AsyncIterator[FastAPI]:
    """Запустить один корпус до подключения маршрутов. Завершить воркер до закрытия пула."""
    settings = await asyncio.to_thread(_settings, database_url, secret_dir, campus_id)
    app = create_app(settings, allow_demo_clock=allow_demo_clock)
    app.state.campus_id = campus_id
    try:
        state = await asyncio.to_thread(_prepare, app, campus_id)
    except BaseException:
        await asyncio.to_thread(app.state.engine.dispose)
        raise
    async with app.router.lifespan_context(app):
        stop = asyncio.Event()
        worker = asyncio.create_task(_work(app, state, stop), name=f"preorder-{campus_id}")
        try:
            yield app
        finally:
            stop.set()
            await worker
